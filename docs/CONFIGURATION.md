# DPC-Client Configuration Guide

> **Version:** 0.31.1
> **Last Updated:** 2026-09-18 — reconciled against `settings.py`; the key
> reference below that date line is generated, not hand-maintained

## Overview

DPC-Client now supports flexible configuration via both configuration files and environment variables. This guide explains all available configuration options.

---

## Configuration Hierarchy

Configuration values are resolved in this order (highest priority first):

1. **Environment Variables** (e.g., `DPC_HUB_URL`)
2. **Config File** (`~/.dpc/config.ini`)
3. **Built-in Defaults**

---

## Configuration File Location

The main configuration file is located at:

```
~/.dpc/config.ini
```

**On Windows:** `C:\Users\<username>\.dpc\config.ini`
**On Linux/Mac:** `/home/<username>/.dpc/config.ini`

---

## Configuration File Naming (Updated v0.6+)

**Current filenames:**
- `privacy_rules.json` - Firewall access control (previously `.dpc_access.json`)
- `providers.json` - AI provider settings (previously `providers.toml`)

**There is no automatic migration, and the old names no longer work.** The filenames
are hardcoded (`service.py`: `PRIVACY_RULES = "privacy_rules.json"`,
`PROVIDERS_CONFIG = "providers.json"`) with no fallback, and nothing in the client
reads `.dpc_access.json` or `providers.toml` — there is no TOML parser in the
dependency tree at all.

**What happens if you still have the old files:** the client does not see them. Missing
`privacy_rules.json` is not an error — the firewall writes a fresh default file instead,
so a pre-v0.6 `.dpc_access.json` full of access rules becomes **silently inert** and
your firewall runs wide-open defaults without saying so.

**Rename them yourself before first run:**
```bash
mv ~/.dpc/.dpc_access.json ~/.dpc/privacy_rules.json
# providers.toml has no automatic equivalent: re-enter the providers in the UI,
# or hand-write ~/.dpc/providers.json (see providers.example.json in the repo).
```

---

## Default Configuration

On first run the client writes **33 sections and 167 keys** into `~/.dpc/config.ini`.
The four below are the ones most people touch; the rest are in
[the complete reference](#complete-reference-every-key-the-code-writes), which is
generated from the code rather than maintained by hand.

```ini
[hub]
url = http://localhost:8000
auto_connect = false

[oauth]
callback_port = 8080
callback_host = 127.0.0.1

[p2p]
listen_port = 8888
listen_host = dual

[api]
port = 9999
host = 127.0.0.1
```

---

## Configuration Options

### Hub Settings (`[hub]`)

#### `url`
- **Description:** The URL of your DPC Federation Hub
- **Default:** `http://localhost:8000`
- **Environment Variable:** `DPC_HUB_URL`
- **Examples:**
  ```bash
  # Local development
  url = http://localhost:8000

  # Production hub
  url = https://hub.example.com

  # Staging environment
  url = https://staging-hub.example.com
  ```

#### `auto_connect`
- **Description:** Automatically connect to Hub on startup
- **Default:** `false` — the client starts offline and you click a login button
- **Environment Variable:** `DPC_HUB_AUTO_CONNECT`
- **Valid Values:** `true`, `false`, `yes`, `no`, `1`, `0`

---

### OAuth Settings (`[oauth]`)

#### `callback_port`
- **Description:** Port for OAuth callback server
- **Default:** `8080`
- **Environment Variable:** `DPC_OAUTH_CALLBACK_PORT`
- **Note:** Must be available on your system

#### `callback_host`
- **Description:** Host address for OAuth callback server
- **Default:** `127.0.0.1`
- **Environment Variable:** `DPC_OAUTH_CALLBACK_HOST`
- **Common Values:** `127.0.0.1`, `localhost`, `0.0.0.0`

---

### P2P Settings (`[p2p]`)

#### `listen_port`
- **Description:** Port for direct TLS P2P connections
- **Default:** `8888`
- **Environment Variable:** `DPC_P2P_LISTEN_PORT`
- **Note:** Must be open in your firewall for incoming connections

#### `listen_host`
- **Description:** Host address to bind P2P server
- **Default:** `dual` — dual-stack, binds both IPv4 and IPv6
- **Environment Variable:** `DPC_P2P_LISTEN_HOST`
- **Common Values:**
  - `dual` - both stacks (the default; IPv6 direct is connection Priority 1)
  - `0.0.0.0` - IPv4 only. Setting this **disables IPv6 direct connections**
  - `127.0.0.1` - Local connections only
  - Specific IP - Bind to specific interface

---

### API Settings (`[api]`)

#### `port`
- **Description:** Port for local WebSocket API (UI ↔ Core)
- **Default:** `9999`
- **Environment Variable:** `DPC_API_PORT`
- **Note:** Used by Tauri UI to communicate with Core Service

#### `host`
- **Description:** Host address for local API server
- **Default:** `127.0.0.1`
- **Environment Variable:** `DPC_API_HOST`

---

### Gateway Settings (`[gateway]`)

The gateway (ADR-041 D1): a second loopback listener that serves `GET /v1/models`,
`POST /v1/chat/completions` (the OpenAI form) and `POST /v1/messages` (the Anthropic
Messages form) to tools on this machine — an IDE plugin such as Continue, Claude Code,
a CLI, a script — from the aliases this node names in `privacy_rules.json`. Off by
default: a new open port is opt-in.

#### `enabled`
- **Description:** Start the gateway with the client
- **Default:** `false`
- **Environment Variable:** `DPC_GATEWAY_ENABLED`

#### `port`
- **Description:** Port the gateway listens on. 9998 is the file server and 9999 the
  local API, so the three loopback listeners are neighbours
- **Default:** `9997`
- **Environment Variable:** `DPC_GATEWAY_PORT`

#### `host`
- **Description:** Read, not chosen: the gateway listens on `127.0.0.1` only, and any
  other value is refused at start with a message naming it (ADR-041 D1)
- **Default:** `127.0.0.1`

**The key.** The first start writes `~/.dpc/.gateway_key` (`secrets.token_urlsafe(32)`)
and never rewrites it: a tool keeps the key in its own config, so a key that changed on
every restart would break it on every restart. Every request carries it as
`Authorization: Bearer <key>`; a request without it, or with a different one, is
answered `401`. **Rotation is the `rotate_gateway_key` command** (the Rotate button on
the Inference Sharing tab, or the local API directly): a new key is written over the
file and swapped into the running listener, so the old key is answered `401` from the
next request on with no restart, and the new one is returned once in clear to paste into
the tool's config. With the listener off the file is still rewritten. The file is
written to a temporary name in the same directory and moved into place, so a client
reading it mid-rotation gets one key or the other and never an empty string. On
Linux/macOS the mode is `0600`; on Windows the mode bits are advisory and the file
inherits the ACL of your home directory, as `.ws_token` does.
The Anthropic form's clients send the same key as `x-api-key: <key>` instead; both
header forms open every route.

**What crosses, and what is refused by name.** Besides the conversation and `tools`, the
gateway carries two more things the peer wire under it already had (ADR-041 D4, amendment
2026-09-14):

- **Reasoning effort.** OpenAI form: `reasoning_effort`. Messages form:
  `output_config.effort`, and `thinking: {"type": "disabled"}`, which is `off`; `enabled`
  and `adaptive` name no depth and ask for the alias's own default, and `budget_tokens` is
  not read. The words are `off, low, medium, high, max` (`xhigh` is read as `high`), and
  where a model's own template named its rungs those are the words that alias knows — a
  word reaching none of them is `400` listing them. The usage row's `served_effort` names
  the rung the call ran on.
- **Images.** An OpenAI `image_url` part carrying a `data:<mime>;base64,<payload>` URL, or
  an Anthropic `image` block with a `{"type": "base64", "media_type", "data"}` source.
  Without tools they travel beside the prompt, so their position among the turns is not
  kept. Beside tools — Claude Code attaches its tools to every request, so every
  screenshot is this case — each image stays in the turn it was sent in, history
  included, and reaches the tools path of the model that runs the call: on a peer's alias
  only when that peer's menu row says `serves_images_with_tools`, which a host that
  predates the field does not (2026-09-17). Refused by name: an `http(s)` URL or a `url`
  source (the gateway fetches nothing from the web); an image past
  `[vision] max_image_size_mb`, answered `413`; images beside tools on an alias that
  cannot see or call tools, or on a peer's alias whose row does not say it serves both
  (`tools_unsupported`); an alias or a peer that says it has no vision path.

Sampling — `max_tokens`, `temperature`, `top_p`, `stop_sequences` — stays the alias
owner's configuration on this node and is not read from the request.

**Reasoning text.** On the OpenAI form a stream carries `reasoning_content` deltas before
the content they precede, as the engine makes them, beside tools too on `llamacpp_server` and
`strata`, where a call still arrives whole at the end; a call with tools on another provider,
and a provider with no stream, gives one delta in front of the answer; a whole message has a
`reasoning_content` field. It is raw: call markup a model wrote while thinking stays in it and calls nothing. On
a peer's alias it rides the frame that ends the answer, so a stream gets it after the text
when the host sent chunks. A provider with none sends none. A client sending the field back
on an assistant turn is neither refused nor read. The Messages form hands over no thinking
block and no reasoning text, only the count (ADR-041 D4, amendment 2026-11-04).

**A client that leaves ends its call.** When a client's connection closes, on either form,
streaming or not, the call ends where it stands and is not retried: the connection to the
engine closes and the card and the queue are let go. It leaves a usage row with what is known,
`counts_source: ours`, counted here over the prompt and what came back, so it counts against
a vendor ceiling, on the low side; a local call with nothing back leaves none. On a peer's alias
this node stops waiting and writes no row, while the host, which no frame can tell, generates
to the end and writes its own. A cold start stops with a client that was alone on it, so a client
whose timeout is shorter than the load is never answered: set it past the load. With another
request on the alias the load goes on for that request.

**What it does not serve, said out loud.** The three routes above are the whole surface.
An IDE client also indexes a repository and completes a line, and those calls —
`/v1/embeddings`, `/v1/completions`, and Anthropic's legacy `/v1/complete` — are answered
`404` with `"code": "endpoint_not_served"` and a sentence naming the route and the two
that are served (`/v1/complete` in the Anthropic envelope). Nothing is implemented behind
them: this node's only embedding model belongs to an agent's memory index, is no provider
alias, and stands in neither serving list, so there is nothing for an embeddings call to
run on — the refusal says that rather than leaving the client to read a bare 404 as a
wrong port (ADR-041 D1, amendment 2026-09-14).

**Two switches, one door.** `[gateway] enabled` above is not the only one: `compute.enabled`
in `privacy_rules.json` governs **both** of this node's doors — the peer door it has always
governed, and this loopback gateway (Mike's call, 2026-09-13). The table between them is AND.
`compute.enabled` is about what this node **gives**, never about what it may **ask**: a
`remote:<peer>:<alias>` row is the peer's door, guarded by the peer's own flag, so a node that
shares nothing still reaches its peers through its own gateway (Mike's call, 2026-09-14):

| `compute.enabled` | `[gateway] enabled` | This node's own aliases | `remote:<peer>:<alias>` rows |
|---|---|---|---|
| `true` | `true` | **Open.** `/v1/models` lists the two serving lists; completions are served | **Open.** Listed and called, one row per proved, connected peer |
| `true` | `false` | **Shut.** No listener at all; the peer door stays open | **Shut.** No listener to ask through |
| `false` | `true` | **Shut.** The listener runs, `/v1/models` lists none of them, and a local or vendor completion is `404` naming `compute.enabled`; the peer door is shut too | **Open.** Listed and called as above — what a peer serves is the peer's to refuse |
| `false` | `false` | **Shut.** Neither door serves anything | **Shut.** No listener to ask through |

The flag is read from the live firewall on every request, so turning sharing off in the UI
(or editing `privacy_rules.json` and reloading) closes the gateway on the next request
without restarting the client — and turning it back on reopens it the same way.

**What it serves.** Only the aliases in the two serving lists of `privacy_rules.json`;
an alias outside them is `404`, and the gateway never falls back to `default_provider`:

```json
"compute": {
  "serving_local": ["ollama_local"],
  "serving_vendor": ["ds_flash"],
  "vendor_quotas": {"ds_flash": 2.0}
}
```

- `serving_local` — aliases whose provider runs on this machine (`ollama`,
  `llamacpp_server`, `strata`, `local_whisper`). The card is the scarce resource: a request queues
  behind peer inference on the same lock, and one that would wait longer than
  `[connection] remote_inference_timeout` is answered `503` (the card is busy). The
  whole list is also what the P2P door serves peers from — every entry, the first being
  what a request naming no provider is served from (amendment 2026-09-18); the older `serving_alias`
  key is still read and folded into this list with a warning, and a file carrying both
  keys with different values is refused at load. A `local_whisper` alias belongs in this
  list — that is how the P2P door offers transcription to a peer who holds the
  permission — but it transcribes and does not chat, so the gateway leaves it off
  `/v1/models` and answers a completion addressed to it `404` saying so. The same
  applies to a peer's `local_whisper` row: it is not listed as `remote:<peer>:<alias>`.
  A `strata` alias serves a peer with checkpointing off unless `guest_conversation_cache`
  is on and the conversation cache has room (ADR-044 amendment of 2026-11-13), and is served
  beside this node's own parked conversations, queued behind an owner call that is
  running. A peer's request may start a stopped engine when the card is free, and while
  the engine loads the peer gets the refusal code `provider_loading` (ADR-044 point 9).
- `serving_vendor` — aliases whose provider is a paid API (`anthropic`, `deepseek`,
  `neuraldeep`, `zai`, `openai_compatible`, `gemini`, `github_models`, `gigachat`). Money is the
  scarce resource, so **every entry needs a ceiling in `vendor_quotas`** — one number per
  alias, per caller, per UTC calendar day; a vendor alias without one is a configuration
  error refused at load with a message naming it (ADR-041 D5). The ceiling is compared in
  the currency the serving provider itself reports for its calls, read at runtime from the
  usage row it just priced — not a fixed USD, and a `currency` key on that provider's
  `providers.json` entry is read only as a fallback when a provider reports an amount with
  no currency of its own. A row in any other currency is not counted toward the ceiling:
  it is left out of the sum without a warning, neither converted nor refused. Rows whose
  `cost_basis` is `charged` or `unknown` count — `unknown` means the vendor's billing mode
  could not be read, and such a call is counted as debited, so an unreadable wallet does
  not open the ceiling (fail-closed, Mike's call, 2026-09-28); only a
  `list_price_reference` row is left out, since it states what a call would have cost on
  a metered key, not a debit against this one. The day's spend is read from the node ledger (`~/.dpc/ledger/`),
  so it survives a restart; at or over the ceiling the gateway answers `429` naming the
  alias, the ceiling and the spend (ADR-041 D3, amendment 2026-09-28).
  The P2P door serves these aliases too since 2026-09-28 (Mike's call, ADR-041 D5
  amendment): to a peer that `allow_nodes` / `allow_groups` admits and that names the
  alias — never as the default for a request naming none, which stays the first
  `serving_local` entry — under the same ceiling counted per peer (`insufficient_quota`
  on the wire) and without waiting for the card. A guest's prompt then leaves this node
  for the vendor under the owner's key, and the guest's menu row says so
  (`provider_kind: vendor`, the vendor named by `type`). Whether the vendor's terms allow
  that is the owner's to check: DPC does not read them.
  A `neuraldeep` alias is priced in roubles: its usage rows carry `cost_amount` and
  `cost_currency: RUB` beside `cost_basis`, and its ceiling in `vendor_quotas` is compared
  in RUB, never folded into the USD tables the DeepSeek/Z.AI aliases price from — the
  provider's own report of `cost_amount`, present or absent, is what decides who prices a
  call, never a match against a model name. Its prices come live from the vendor's public
  list (`https://neuraldeep.ru/api/public/wallet-prices`, no key), fetched on the first
  priced call after start and at most once a day, cached at
  `~/.dpc/cache/neuraldeep_wallet_prices.json` (`$DPC_HOME` honoured). If a fetch fails
  the cached list is used and its age is logged; with no cache the cost is recorded as
  unpriced (`cost_amount: null` with `cost_unpriced_reason`), never as zero. Every priced
  call carries `cost_price_list_at`, the date of the list it was priced from, and
  `cost_basis`: `charged` for a wallet key, `list_price_reference` for a key whose
  `/v1/limits` reports `billing_mode: subscription` (the amount is what the call would
  have cost, not a debit), `unknown` when `/v1/limits` could not be read.

  **On a subscription key, `vendor_quotas`'s money ceiling never trips** — its rows are
  `list_price_reference`, excluded from the sum by design above — so a guest served that
  alias is bounded instead by the vendor's own request/token units (ADR-041 D5, amendment
  2026-09-29):

  ```json
  "compute": {
    "vendor_request_quotas": {"nd_free": {"per_session": 100, "per_week": 500}},
    "vendor_token_quotas": {"nd_free": {"per_day": 200000}},
    "vendor_owner_reserve": {"nd_free": 0.25}
  }
  ```

  - `vendor_request_quotas.<alias>` — `per_session` and/or `per_week`, request counts
    per guest inside the vendor's own fixed window (its `resets_at` minus the window's
    length — a 3h grid or an ISO week — never a rolling lookback). Counted against every
    alias sharing the same vendor account (an alias and its `-noreason` twin share one
    key), not only the one named. A subscription alias with neither field set is refused
    to a guest with **`misconfigured`** (503, no `Retry-After`) rather than
    `insufficient_quota` — naming the missing setting: this is a gap in the owner's own
    configuration, and waiting does not close it the way a spent window does. **`0` on
    either field means "no guest calls on this window at all"** and refuses every guest —
    it is a deliberate ceiling, not "unset"; the Inference Sharing tab's badge reads
    "guests off" rather than "0 / 3h" for it.
  - `vendor_token_quotas.<alias>.per_day` — prompt+completion tokens per guest per UTC
    day; optional, a proxy for the vendor's money-based daily gate. `0` means the same
    "no guest calls" as above.
  - `vendor_owner_reserve.<alias>` — a fraction in `[0, 1)` (default `0.25`) of the
    vendor's own window kept out of reach of guests as a whole. Checked against the
    vendor's own **live `remaining`** for the window (from the provider's cached
    `/v1/limits` read, accepted up to 5 minutes old — see below): a guest is admitted
    only while `remaining - 1` still leaves `floor(reserve * limit)` untouched, which
    covers the owner's own spend on the key and any other client of it, not only this
    node's own guest rows (a purely row-counted reserve saw none of that spend). An
    unreadable `remaining`, or a window with no usable `limit` at all, refuses
    fail-closed rather than skip the check.
  - The vendor's own `daily_capacity.exhausted` (from `/v1/limits`) refuses every caller
    alike, guest or owner, since it is the vendor's own hard stop — the one guest ceiling
    here that also reaches the gateway's own loopback client.
  - **A failed `/limits` read reaches for the last known-good read first** (P2b, ADR-041
    D5 amendment 2026-09-29): `NeuralDeepProvider.get_balance()` accepts a cached read up
    to 5 minutes old (`STALE_QUOTA_MAX_AGE`) before answering `billing_mode: null` —
    `quota_age_sec` on the answer says how old it is. Past that age, or with nothing
    cached, **the two doors answer differently on purpose**: the peer door has nothing
    else standing between a guest and the vendor key and refuses fail-closed; the
    gateway's own loopback client is the owner, for whom an unreadable vendor quota is
    the vendor's stop and not this node's, so that path proceeds fail-open, unchanged
    from before this amendment. The *rule* — what counts, and against what ceiling —
    cannot diverge between the two doors, since both call the one function in
    `guest_vendor_quota.py`; this fail-open/fail-closed split is the one place they are
    meant to differ.
  - An unread vendor account id (`CoreService._provider_account_id` answering `None` for
    a loaded alias) refuses with `misconfigured` rather than falling back to counting the
    alias alone, which could undercount an account shared with another alias.
  - A `billing_mode` this node has never read off a vendor — anything but `subscription`
    or the one wallet value documented above, `pay_per_use` — refuses rather than being
    treated as a wallet by default.
  - Every refusal under this ceiling carries `retry_after_sec` when the host knows when it
    clears (a window reset or seconds to UTC midnight, recomputed from the window's own
    `resets_at` at refusal time — never a value cached earlier), except `misconfigured`,
    which carries none (waiting never clears it): on the wire (`REMOTE_INFERENCE_RESPONSE`,
    v1.8) for a peer, and as an HTTP `Retry-After` header on the gateway's `429`.
  - Keyed by alias like `vendor_quotas`, so an alias rename carries these keys too.
  - The guest ceiling and the reserve floor are both an integer number of requests
    (`floor()`ed, matching the Inference Sharing tab's own `guestShareOfWindow`): a limit
    of 401 at a 25% reserve admits 300 guest requests, not 300.75.
  - Known, accepted drift: no per-guest requests-per-minute ceiling, so a host's own 429
    retry (card A-GUEST-WAITS-UP-TO-TEN-MINUTES-WHILE-THE-HOST-RETRIES-A-429-ON-A-SHARED-
    VENDOR-KEY) and calls a guest runs in parallel can still overrun these ceilings by a
    few rows before the next request is refused.
  A NeuralDeep endpoint configured as `openai_compatible` is not supported for pricing:
  that type has no price of its own, so its calls are priced by model name against the
  USD tables — unpriced where the name matches nothing, in dollars where it reads like a
  DeepSeek or Z.AI model. Configure it with the `neuraldeep` type.
- A `remote_peer` or `dpc_agent` alias may stand in neither list: what is shared is not
  shared onward (ADR-041 D7).

**What it costs a peer.** The owner sets a price for what this node serves; the same block
holds it (ADR-041 D3, amendment). The peer door applies it, the loopback gateway does not
charge its own machine:

```json
"compute": {
  "currency": "USD",
  "tariff_currency": {"ollama_local": "RUB"},
  "serving_tariff": {"ollama_local": [{"from": "2026-09-01", "in": 20, "out": 60}]},
  "free_nodes": ["dpc-node-alice-123"],
  "free_groups": ["friends"]
}
```

- `currency` — the **default** ISO 4217 code the rates below are in, checked against the
  standard's list: it prices every local alias, and a vendor alias whose provider names no
  billing currency.
- `tariff_currency` — per alias, the ISO 4217 code that alias's tariff is in, over
  everything else. Each alias resolves its unit in this order (ADR-041 D3, amendment of
  2026-09-28): its own `tariff_currency` entry; for an alias in `serving_vendor`, the
  currency its provider bills in — the same one its daily ceiling is counted in, so a
  NeuralDeep alias is priced in RUB and a DeepSeek or Z.AI alias in USD; then `currency`;
  then nothing, meaning no tariff is declared for that alias and every call on it is a gift.
  An invalid code is refused at load and at save, naming the alias. Nothing is converted
  between currencies: a rate is a number in its alias's unit. A vendor alias that used to
  be priced in `currency` now takes its provider's unit unless it names its own here.
- `serving_tariff` — per alias, dated entries `{from, in, out}` in that alias's currency per 1M
  prompt and per 1M output tokens. The newest entry whose `from` is on or before the call's
  UTC day applies; an alias with no entry is a gift. Reasoning is billable output at `out`.
  A rate that is negative, non-finite (`NaN` and `Infinity` are JSON literals) or malformed
  is refused at load and at save, naming the alias and the field.
- `free_nodes` / `free_groups` — which of the peers already allowed are served at zero.
  Every entry must also be in `allow_nodes` / `allow_groups`: the allow lists are the door,
  and a free list only distinguishes among those already through it. Inside a declared
  tariff a free peer gets a rate of `0` — a price; with nothing declared it gets the same
  gift as everyone else.
- Each served call leaves the applied rates, their currency, the dated entry and the
  amount on the host's usage row (`tariff_in`, `tariff_out`, `tariff_currency`,
  `tariff_at`, `tariff_amount`) and sends the same group to the guest, whose row copies it
  and keeps `cost_amount` null. `cost_amount` (with its `cost_currency`) is only ever what
  a call cost the node that ran it; a guest row leaves it null and carries
  `cost_unpriced_reason` instead.
  Resetting the rules to defaults rewrites the block and drops the tariff with it.

**Reading the door from the UI.** Four commands on the local API answer for the gateway
itself. `get_gateway_state` says whether it is enabled in `config.ini` and whether a
listener is actually holding the port — the two differ whenever the door refused to open
— with the port, the bind, the key masked (`sk-…abcd`), the key file, the two serving
lists, the refusal that stopped them being classified where there is one, and
`compute.enabled`. `rotate_gateway_key` is the rotation described above.
`get_gateway_client_lines` returns the paste-ready configuration for Continue, Cursor,
Claude Code (twice: the shell exports and the settings JSON) and curl with the key in
clear — the three examples on this page are that
command's own output, compared by a test so the page and the button cannot drift. It
answers with the same menu `/v1/models` lists, a proved peer's `remote:<node id>:<alias>`
models included and not this node's serving lists alone, as `menu` — one entry per model,
with the `id` a client is configured with, the short `label` a dropdown shows and the
`context_window` that model states, `null` where nobody knows it and never missing, so a
reader can tell the two apart — and renders the blocks from it: every model these blocks
offer is one this door serves.
Continue takes one entry per model; Cursor and Claude Code name a single one, the optional
`selected_id` where the menu carries it and this node's first local model otherwise, echoed
back as `selected_id` and named inside the block itself.
`get_peer_provider_menu(peer_id)` returns the rows a named peer would be sent in
`PROVIDERS_RESPONSE`, from the same function that sends them, with `known`, `connected`,
`allowed` and, where the list is empty, the reason in words. Beside them,
`validate_firewall_rules(rules)` checks a rules object and names what is wrong without
saving anything.

**Where they appear.** The Inference Sharing tab of the firewall dialog opens with one
sentence from `get_gateway_state` and `compute.enabled` together — the AND table above,
said in words — and carries the door as block «5. IDE door» (address, configured,
listening, masked key, serving lists, the Rotate button behind a confirm that names the
`401`, and the client blocks collapsed behind the masked key) and the preview as block
«6. What a peer sees», a picker over the peers the application already has a name for,
connected first. Its Validate button sends `validate_firewall_rules` the exact object Save
would write — the whole draft the dialog holds, an edit on any other tab included — not a
narrower copy built from the file on disk.

**Reading the rows back.** Two commands on the local API read the node ledger.
`get_usage_summary` is the owner's burn — every row this node ran itself, folded by
caller, alias and month, each group's `cost` keyed per currency (`{amount, rows}`), with
`cost_free` and `unpriced` counted apart rather than summed in as zero.
`get_inference_usage` reads the same rows by role and answers
with three series: `served`, what this node ran for peers, by the peer that asked and by
the alias that answered, each carrying its own `cost` per currency (what this node spent)
and `tariff` per currency (what it is owed);
`consumed`, what peers ran for it, keyed `remote:<host node id>:<alias>`, where
`cost_amount` is null by construction on every row and the money is `tariff`, what this
node owes, per currency; and `own`,
its own calls on its own key, neither side of a sharing. Both take optional `since` /
`until` ISO datetime bounds, and `get_inference_usage` a `month` of `YYYY-MM` to read one
partition. A tariff that applied over counts nobody could price (`tariff_unpriceable`) and
a call with no tariff declared at all (`untariffed`) are counted apart from the money and
never added into it as a zero. The Inference Sharing tab of the firewall dialog reads
`get_inference_usage` for the current month and shows the three series as three lists.
Both shapes changed on 2026-09-28 with no version bump: a group's `cost_usd` became
`cost` keyed per currency, with `cost_free` counted beside `unpriced`; the only caller in
this tree is the UI (`InferenceUsage.svelte`, `get_inference_usage`).

**Shape and limits.** `model` in a request is the alias; `/v1/models` lists the aliases
with `owned_by` `local` or `vendor`. `stream: true` yields the text as it is made,
followed by `data: [DONE]`; where the answer arrives whole — an image on either route, a
provider or a peer host with no streaming path — it is one chunk, as this door wrote for
everything before 2026-09-14. Every
completion leaves one usage row with `caller_kind = gateway` in the node ledger. A
request whose `Host` header is neither `127.0.0.1:<port>` nor `localhost:<port>` is
answered `400`.

**Example** (Continue, `config.json`):
```json
{
  "models": [{
    "title": "DPC ollama_local",
    "provider": "openai",
    "apiBase": "http://127.0.0.1:9997/v1",
    "apiKey": "<contents of ~/.dpc/.gateway_key>",
    "model": "ollama_local"
  }]
}
```

**The Anthropic Messages form.** `POST /v1/messages` takes the request as the Anthropic
SDKs and Claude Code send it — `model` is the alias, `system` a string or text blocks,
`messages` the user/assistant turns — and answers with one `message` object holding one
text block; an error is the Anthropic envelope (`not_found_error` for an alias outside
the lists, `rate_limit_error` for a spent vendor ceiling, `api_error` for a provider
failure). **Tools cross the door** (since 2026-09-14, on a local alias): `tools` in
either form reach the model, a call comes back as a `tool_use` block with
`stop_reason: "tool_use"` (OpenAI form: `tool_calls` with `finish_reason: "tool_calls"`),
and the next request carrying `tool_result` (OpenAI: `role: "tool"`) completes the round
trip. Forcing is not available — `tool_choice` `any` / `tool` / `required` and
`parallel_tool_calls: false` are refused with 400, because every provider here runs
`auto`. A peer alias (`remote:<node>:<alias>`) carries tools too since 2026-09-14
(DPTP v1.7), and is refused with 400 only when the peer's own menu row does not say
`supports_tools` — its host refuses the same request on the wire, so the refusal here
merely saves the round trip. **The stream is real** on either route:
`stream: true` yields text deltas as they are produced, with the cumulative
usage in `message_delta` (OpenAI: the usage-only chunk under `stream_options.include_usage`)
equal to the usage row of the same request; a tool call arrives as one block at the end,
and a provider or a host that hands the answer back whole still yields one delta. `max_tokens`, `temperature`, `thinking` and the rest are
accepted and ignored: sampling is the alias's own configuration on this node.

**Example** (Claude Code, environment):
```bash
export ANTHROPIC_BASE_URL=http://127.0.0.1:9997
export ANTHROPIC_API_KEY='<contents of ~/.dpc/.gateway_key>'
export ANTHROPIC_MODEL=ollama_local        # the one model /v1/models lists
export CLAUDE_CODE_MAX_CONTEXT_TOKENS=215040
```
`ANTHROPIC_AUTH_TOKEN=<key>` (sent as `Authorization: Bearer`) works in place of
`ANTHROPIC_API_KEY`. Every value in this block is rendered through `shlex.quote`,
so an alias with a space in it (`qwen3.8 27b Mythos`) arrives as one word.
`CLAUDE_CODE_MAX_CONTEXT_TOKENS` is the window of the model the block names, taken
from the same `context_window` `/v1/models` carries for that row; without it that
client assumes 200k for a model name it does not recognise, which is below this
node's own alias. Where nobody states a window the line is **absent** rather than
guessed, and the client keeps its own assumption.
Not verified against a live Claude Code run at the time of writing; the shape is
verified by the test suite.

**Example** (Claude Code, `~/.claude/dpc-settings.json`):
```json
{
  "env": {
    "ANTHROPIC_AUTH_TOKEN": "<contents of ~/.dpc/.gateway_key>",
    "ANTHROPIC_BASE_URL": "http://127.0.0.1:9997",
    "API_TIMEOUT_MS": "3000000",
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL": "ollama_local",
    "ANTHROPIC_DEFAULT_SONNET_MODEL": "ollama_local",
    "ANTHROPIC_DEFAULT_OPUS_MODEL": "ollama_local",
    "CLAUDE_CODE_TOTAL_TOKENS_REMINDER": "off",
    "CLAUDE_CODE_MAX_CONTEXT_TOKENS": "215040"
  }
}
```
Saved under that name, it is read by `claude --settings ~/.claude/dpc-settings.json`.
A settings file works unchanged on Windows, Linux and macOS, while the `export` block
above is POSIX shell only. The same door, the same key and the same model as that block:
the key is under the `ANTHROPIC_AUTH_TOKEN` name (sent as `Authorization: Bearer`), the
base URL carries no `/v1`, and `CLAUDE_CODE_MAX_CONTEXT_TOKENS` is present on the same
condition and with the same number — absent where nobody states a window. All three tier
pins name the one selected model, because that client sends its background and subagent
calls to the small and the large tier, and a tier left unpinned would name a model this
door does not serve. The other three values are the owner's working configuration rather
than this client's documentation: a long `API_TIMEOUT_MS` for a local model that answers
slowly, no non-essential traffic out of a loopback door, and the token reminder off
because the window is stated above it. Every value is a JSON string, the numeric ones
included, and no value is shell-quoted — an alias with a space (`qwen3.8 27b Mythos`)
goes in as it is. JSON carries no comment, so the menu note the `export` block writes
after a `#` stands beside this block in the UI rather than inside it.

**A peer's model, through your own gateway.** After the two local lists, `/v1/models`
shows one row per alias each connected peer serves to this node, named
`remote:<node_id>:<alias>` and owned by that node — the same form a peer's provider has
everywhere else on this node. A completion on such a name travels the P2P path to that
peer (`REMOTE_INFERENCE_REQUEST`) and is served only while the peer is connected over
direct TLS, where its key has been proved (ADR-041 D2); a peer reached over WebRTC, a
relay or gossip is answered `503` naming the rule, never served from a local alias
instead. The peer's own firewall decides what it serves you: a refusal comes back with
the host's own code and the status the cause deserves — `400` (`invalid_value`,
`tools_unsupported`), `403` (`not_allowed`, `identity_unproved`, `onward_sharing_refused`),
`404` (`model_not_found`, also when the alias is not on its menu), `429`
(`insufficient_quota`) or `503` (`unrated`, `misconfigured`, `provider_unavailable`,
`provider_loading`) — and `502` (`peer_refused`) only for a refusal that carries no code
this door knows (see *refusal code* in [GLOSSARY.md](./GLOSSARY.md)). The peer's card and quota bound
the call — this node's card lock and `vendor_quotas` are not consulted — and a peer
that does not answer within `[connection] remote_inference_timeout` is `504`. The row
this node writes says `route = peer` under the request id both nodes share, with the
peer's token counts and its price copied when it sent them and `cost_amount` left null
when it did not: this node did not run the call and does not price it. **The
conversation, its tools and the stream all cross** since 2026-09-14 (DPTP v1.7): the
turns travel un-flattened, `tools` reach the host's model, and `stream: true` brings
REMOTE_INFERENCE_CHUNK frames back as the host makes the answer. The counts and the
usage row are still built from the response that ends the stream — nothing is counted
off a delta — so a stream cut before that response leaves this node no row at all while
the host keeps its own. A host too old to know these fields ignores them and answers
whole, and your editor then shows the whole reply as one chunk the moment it lands,
which is what every peer-routed answer did before that date. A request too large for one
64 MiB DPTP frame — tools plus a long conversation can reach it — is `413` before a byte
leaves this node.

**What a host sees, what a guest gets.** Sharing compute is trusting the host as a
person, not only as a machine (Mike's call, 2026-09-14; ADR-041 D7, amendment
2026-09-14).

- The host's machine receives the prompt in plaintext by construction — decryption
  happens *at* the host, whichever encrypted path (direct TLS, WebRTC/DTLS, or the
  relay/gossip hybrid scheme) carried it — and the host can read it if they choose.
  This application shows, stores and logs none of it: `handle_inference_request`
  logs only the peer id, the request id and `images=N tools=N` — how many pictures and tools
  the call carried, counted and never quoted — and the usage row above
  carries counts, duration, served effort, tariff and proof — never prompt or answer
  text. Checked on the engine side too (Zcode, 2026-09-14, one machine, default
  verbosity): `llama-server` and Ollama write counters and timings, not content,
  unless a host turns on `-v` or the engine's own request-body logging, neither of
  which DPC turns on by default — and this application cannot prove to a guest that a
  host has not. Two-sided: the node whose model you call sees your prompt in full;
  serving peers means their prompts arrive on your machine and you could read them.
- A host's own model settings — weights, quantization, template, context, sampling,
  output ceiling — are what a served call runs at; there is no per-guest override and
  no `max_tokens` on the wire. The one exception is reasoning effort, the caller's
  preference under the host's own cap (above). A guest's protection against an
  unbounded reply is the declared tariff and the host's ceiling, not a number it
  sends.
- A guest should see the host's full effective settings, even the ones it cannot
  change, before choosing to route a request there — a future menu card's job; this
  paragraph states only the principle.

---

### System Settings (`[system]`)

#### `auto_collect_device_info`
- **Description:** Automatically collect device context on startup
- **Default:** `true`
- **Environment Variable:** `DPC_AUTO_COLLECT_DEVICE_INFO`
- **Valid Values:** `true`, `false`, `yes`, `no`, `1`, `0`
- **Note:** Generates `~/.dpc/device_context.json` with hardware/software specifications

#### `collect_hardware_specs`
- **Description:** Include hardware details (CPU, RAM, GPU, storage) in device context
- **Default:** `true`
- **Environment Variable:** `DPC_COLLECT_HARDWARE_SPECS`
- **Valid Values:** `true`, `false`
- **Requires:** `auto_collect_device_info = true`
- **Privacy:** Hardware specs use privacy-rounded tiers (e.g., "32GB" instead of "31.8GB")

#### `collect_dev_tools`
- **Description:** Include development tools and package managers in device context
- **Default:** `true`
- **Environment Variable:** `DPC_COLLECT_DEV_TOOLS`
- **Valid Values:** `true`, `false`
- **Collects:** Git, Docker, Node, npm, Python, Rust, package managers (pip, poetry, npm, etc.)

#### `collect_ai_models`
- **Description:** Include installed AI models (e.g., Ollama models) in device context
- **Default:** `false` (opt-in for privacy)
- **Environment Variable:** `DPC_COLLECT_AI_MODELS`
- **Valid Values:** `true`, `false`
- **Privacy Note:** Disabled by default. Enable only if you want to share compute resources with peers.

#### `shell_memory_limit_mb`
- **Description:** Memory ceiling, in MB, for one agent command and everything it started, summed (`run_shell`, `read_document`'s DjVu tools, the git tool); not a limit per process. Past it they are all killed and the agent is told the number and this key.
- **What a command leaves running:** the ceiling holds while the command's first process lives. Once that process has exited nothing watches what it left: a server stays, and a runaway stays too, until it ends or the backend stops. On Windows nothing kills it at the timeout either: something that still holds the command's output (a `start` from cmd always does) makes the call wait out its timeout; `run_shell` then returns with a sentence that says so, and the git tool and the DjVu tools return their ordinary result. Kill (the second press of Stop) ends what the command left while the call still waits, and the call returns at once; once the call has returned nothing reaches it.
- **Default:** `8192`
- **Environment Variable:** `DPC_SHELL_MEMORY_LIMIT_MB` overrides the file; `DPC_SYSTEM_SHELL_MEMORY_LIMIT_MB` is honoured below it
- **Valid Values:** a whole number of MB; `0` turns the ceiling off
- **Applies:** at the next command, no restart — the file is re-read when its modification time or size changes. An environment variable is fixed for the life of the process, so while one is set an edit here changes nothing until it is removed and the service restarted
- **Bad value:** a value that is not a number is logged once and the default `8192` is used; it never stops the agent tools from loading
- **In the app:** the Agent map's D-PC backend card shows "RAM limit per command" (`shell_memory_limit_mb` and `shell_memory_limit_source` in the `list_processes` answer) and its Edit writes this key through the `set_shell_memory_limit` command; with an environment variable set the card is read-only and says which variables decide

**Example Configuration:**
```ini
[system]
auto_collect_device_info = true
collect_hardware_specs = true
collect_dev_tools = true
collect_ai_models = false  # Opt-in only
shell_memory_limit_mb = 8192  # 0 = off
```

**Device Context Schema:**

As of schema version **1.1**, device context includes a `special_instructions` block that provides AI systems with interpretation guidelines, privacy rules, and usage scenarios. See [DEVICE_CONTEXT_SPEC.md](DEVICE_CONTEXT_SPEC.md) for complete specification.

**Special Instructions Block:**
- **Interpretation rules:** How to map GPU specs to model capabilities, CUDA version compatibility
- **Privacy rules:** Which fields to filter (executable paths), what to share by default
- **Update protocol:** Auto-refresh behavior, staleness detection (>7 days old)
- **Usage scenarios:** Local vs remote inference, dev environment detection, cross-platform commands

**Example Use Cases:**
- AI can recommend "Your RTX 3060 (12GB) can run llama3:13b" without asking about hardware
- Platform-specific commands: "Windows detected → use winget" vs "Linux → use apt"
- Privacy-safe sharing: Only OS version and dev tools shared by default, hardware requires firewall rules
- Staleness detection: If context is >7 days old, AI suggests restarting client to refresh

---

## Complete Reference: every key the code writes

<!-- BEGIN GENERATED CONFIG REFERENCE -->

Every section and key `_create_default_config` writes into a fresh `~/.dpc/config.ini`: **35 sections, 196 keys**. Generated from `settings.py` by `tools/config_reference.py` — edit the code, then re-run it; do not hand-edit between the markers.

An empty default means the key is written blank and the feature stays off until you fill it in. Every key also accepts an environment variable named `DPC_<SECTION>_<KEY>` in upper case.

#### `[agent_chat]`

| Key | Default | Notes |
|---|---|---|
| `cc_display_name` | `CC` | The name an external agent (Claude Code, ZCode or another harness) goes by in 1:1 agent chats without --as, and in groups where this node registered no tag (mentions match it) |

#### `[api]`

| Key | Default | Notes |
|---|---|---|
| `port` | `9999` |  |
| `host` | `127.0.0.1` |  |

#### `[background_models]`

| Key | Default | Notes |
|---|---|---|
| `model_child` | `false` | Run background models (Whisper, GLiNER and bge-m3) in an isolated child process that exits when idle to return memory (ADR-055); false keeps the in-process path |
| `whisper_idle_s` | `30` | Exit an idle Whisper model child (and its CPU twin unless cpu_idle_unload_s is set) after this many seconds without calls (ADR-055 D2); 0 = never |
| `gliner_idle_s` | `30` | Exit an idle GLiNER model child after this many seconds without calls (ADR-055 D2); the card child exits when its stint ends; 0 = never |
| `embedding_idle_s` | `30` | Exit an idle embedding model (bge-m3) child after this many seconds without calls (ADR-055 D2); the card child exits when its stint ends; 0 = never |

#### `[comfyui]`

| Key | Default | Notes |
|---|---|---|
| `idle_unload_s` | `300` | Unload ComfyUI models via POST /free (frees VRAM) after this many idle seconds; 0 = never |
| `api_url` | `http://127.0.0.1:8188` | This node's ComfyUI server, used when a tool is given no api_url |
| `queue_poll_s` | `5` | How often DPC reads ComfyUI's queue for jobs not queued through DPC; 0 = never |
| `install_dir` | *(empty)* | ComfyUI's folder (holding main.py); with python set, DPC starts and stops ComfyUI itself |
| `python` | *(empty)* | The Python interpreter that runs ComfyUI's main.py; set together with install_dir |
| `extra_args` | *(empty)* | More arguments for main.py; --listen and --port are DPC's |

#### `[connection]`

| Key | Default | Notes |
|---|---|---|
| `enable_hole_punching` | `false` | Try DHT-coordinated UDP hole punching (Priority 4) - DISABLED: lacks DTLS encryption (v0.10.0) |
| `ipv6_timeout` | `60` | Includes 30s pre-flight check + 30s SSL handshake |
| `ipv4_timeout` | `60` | Includes 30s pre-flight check + 30s SSL handshake |
| `webrtc_timeout` | `30` |  |
| `hole_punch_timeout` | `15` |  |
| `relay_timeout` | `20` |  |
| `gossip_timeout` | `5` | How long to wait before falling back to gossip |
| `remote_inference_timeout` | `1200` |  |
| `hello_timeout` | `10` | Seconds the listener waits for the TLS handshake, and again for HELLO after its challenge |
| `max_pending_hellos_per_ip` | `8` | Inbound connections one address may hold before HELLO_ACK |
| `max_proved_connections_per_ip` | `8` | Inbound connections past the identity check one address may hold; the next new node from it is closed before HELLO_ACK |
| `link_silence_timeout` | `90` | Seconds of silence after which a direct TLS link is declared dead |
| `reconnect_slow_interval_max_seconds` | `900` | After five fast reconnect attempts to a peer we keep, retry from 60 s, doubling to this ceiling (±20 % jitter), until it answers, the user disconnects it or it leaves every shared group. Off when `[p2p] auto_connect_node_groups` is off |

#### `[conversations]`

| Key | Default | Notes |
|---|---|---|
| `default_persist_p2p_history` | `false` | Persist P2P chat history by default (false = ephemeral, synced from peer) |
| `default_persist_telegram_history` | `true` | Persist Telegram chat history by default |

#### `[dht]`

| Key | Default | Notes |
|---|---|---|
| `enabled` | `true` | Enable DHT peer discovery |
| `port` | `8889` | UDP port for DHT RPCs (TLS port + 1) |
| `k` | `20` | Kademlia k parameter (nodes per bucket) |
| `alpha` | `3` | Parallelism factor for iterative lookups |
| `bootstrap_timeout` | `30` | Bootstrap timeout in seconds |
| `lookup_timeout` | `10` | Lookup timeout in seconds |
| `bucket_refresh_interval` | `3600` | Bucket refresh interval (1 hour) |
| `announce_interval` | `3600` | Re-announce interval (1 hour) |
| `seed_nodes` | *(empty)* | Comma-separated list of seed nodes (ip:port) |

#### `[discord]`

| Key | Default | Notes |
|---|---|---|
| `enabled` | `false` | Enable the Discord bot integration |
| `bot_token_env` | *(empty)* | Name of an environment variable holding the bot token (read instead of bot_token when set) |
| `bot_token` | *(empty)* | Bot token, if not taken from bot_token_env |
| `guild_id` | *(empty)* | Discord server (guild) ID |
| `allowed_channel_ids` | `[]` | JSON array of channel IDs the bot answers in; empty = every channel |
| `ark_channel_id` | *(empty)* | Channel ID the agent posts its own messages to; empty = it posts nowhere |
| `agent_id` | *(empty)* | Agent that answers on Discord; empty = the first agent in ~/.dpc/agents/ |
| `mirror_group_id` | *(empty)* | DPC group that mirrors Discord conversations; empty = no mirror |

#### `[discord.conversations]`

| Key | Default | Notes |
|---|---|---|
| `ttl_minutes` | `30` | A user's conversation resets after this many idle minutes |
| `max_messages` | `50` | Messages kept per user conversation |

#### `[discord.guardrails]`

| Key | Default | Notes |
|---|---|---|
| `rate_limit_per_user_max` | `10` | Messages one user may send per window |
| `rate_limit_per_user_window` | `600` | Per-user window in seconds |
| `rate_limit_global_max` | `60` | Messages all users together may send per window |
| `rate_limit_global_window` | `3600` | Global window in seconds |
| `response_delay_seconds` | `3` | Pause before the bot answers |
| `url_whitelist` | *(empty)* | Comma-separated domains whose links are kept in user text, others removed; empty = no filtering |

#### `[dpc_agent]`

| Key | Default | Notes |
|---|---|---|
| `unbacked_claim_return_round` | `true` | Withhold an answer reporting a job with an id nothing produced in a tool-less turn and ask once more; false = show it marked |

#### `[file_transfer]`

| Key | Default | Notes |
|---|---|---|
| `chunk_size` | `auto` | auto = per file, by size, tier and measured rate (64 KiB / 1 MiB / 4 MiB); a size (65537, 64KiB, 1MiB) fixes every file's, capped by the tier on every link but direct TLS; either way raised to keep the CRC list within 2^17; the legacy 65536 reads as auto (logged once) |
| `chunk_delay` | `0` | Pause after each window of chunks in seconds; 0 = none; the legacy 0.001 reads as 0 (logged once), any other value is honoured |
| `background_threshold_mb` | `50` | Background transfer threshold in MB |
| `direct_tls_only_threshold_mb` | `100` | Direct TLS preference threshold in MB |
| `max_concurrent_transfers` | `3` | Max concurrent file transfers |
| `verify_hash` | `true` | Verify file hash after transfer (SHA256) |

#### `[gateway]`

| Key | Default | Notes |
|---|---|---|
| `enabled` | `false` | Serve /v1/models, /v1/chat/completions and /v1/messages to local tools (ADR-041). This node's own aliases need `compute.enabled` in privacy_rules.json too — open only when both are true — while a peer's `remote:<peer>:<alias>` needs this switch alone |
| `port` | `9997` | 9998 is the file server, 9999 the local API |
| `host` | `127.0.0.1` | Not configurable: any other value is refused at start (ADR-041 D1) |

#### `[gossip]`

| Key | Default | Notes |
|---|---|---|
| `enabled` | `true` | Enable gossip protocol |
| `max_hops` | `5` | Maximum hops for message forwarding |
| `fanout` | `3` | Number of random peers to forward to |
| `ttl_seconds` | `86400` | Message TTL (24 hours) |
| `sync_interval` | `300` | Anti-entropy sync interval (5 minutes) |

#### `[history]`

| Key | Default | Notes |
|---|---|---|
| `reject_unsigned` | `false` | Refuse a record, live or synced, whose signature this node cannot check (stored labelled `verification: legacy` either way) |

#### `[hole_punch]`

| Key | Default | Notes |
|---|---|---|
| `udp_punch_port` | `8890` | UDP port for hole punching |
| `dtls_handshake_timeout` | `3` | DTLS handshake timeout (seconds) |

#### `[hub]`

| Key | Default | Notes |
|---|---|---|
| `url` | `http://localhost:8000` |  |
| `auto_connect` | `false` |  |

#### `[knowledge]`

| Key | Default | Notes |
|---|---|---|
| `cultural_perspectives_enabled` | `false` | Include cultural perspective analysis in knowledge extraction |
| `cold_fallback_provider` | *(empty)* |  |

#### `[knowledge_graph]`

| Key | Default | Notes |
|---|---|---|
| `backend` | `sqlite` | Agent graph store: sqlite or grafeo; an agent's own kg_backend in its config.json overrides it |
| `gliner_device` | `auto` | Where the GLiNER entity model runs: auto, cpu or cuda. auto = an agent's own gliner_device in its config.json, else cuda when torch sees a card; any other value overrides the agents |
| `gliner_idle_unload_s` | `300` | Unload the GLiNER entity model (frees RAM/VRAM) after this many idle seconds; 0 = never |

#### `[local_engines]`

| Key | Default | Notes |
|---|---|---|
| `model_files_dir` | *(empty)* | Empty = ~/.dpc/models. Set from the Providers editor ("Model files folder"); must be an absolute path to a writable folder |
| `swap_when_idle` | `false` | Off until the card queue is live-checked: an idle-by-call holder was swapped out mid agent loop (ADR-044 amendment 2026-11-02) |
| `swap_wait_s` | `300` | How long a swap waits for a busy holder before refusing; 0 = do not wait |
| `caller_idle_s` | `120` | A peer or gateway client counts as busy this long after its last call; 0 = no window |
| `min_free_ram_mib` | `2048` | Minimum free physical RAM in MiB required before starting a local engine; 0 = disabled |
| `min_free_commit_mib` | `4096` | Minimum Windows free commit in MiB (GlobalMemoryStatusEx) required before starting a local engine; 0 = disabled, ignored off Windows |
| `min_free_cpu_cores` | `1` | Minimum free logical CPU cores (<50% load over a primed start window) required before starting a local engine; 0 = disabled |

#### `[local_transcription]`

| Key | Default | Notes |
|---|---|---|
| `enabled` | `true` | Enable local Whisper transcription (v0.13.1+) |
| `fallback_to_openai` | `true` | Fallback to OpenAI API if local fails |
| `max_file_size_mb` | `25` | Deprecated fallback when max_duration_seconds is empty: max audio file size in MB for local transcription |
| `max_duration_seconds` | *(empty)* | Max audio duration in seconds for local Whisper; 0 = unlimited, empty = legacy max_file_size_mb |
| `idle_unload_s` | `300` | Unload the model (frees VRAM) after this many idle seconds; 0 = never |
| `queue_wait_s` | `600` | How long a person's transcription may wait in line for the GPU; 0 = do not wait |
| `cpu_max_s` | `600` | The CPU takes a transcription only when its estimate is within this many seconds; 0 = never use the CPU |
| `cpu_max_audio_s` | `300` | Audio longer than this never goes to the CPU; 0 = never use the CPU |
| `cpu_contention_factor` | `1.0` | The CPU's estimate is multiplied by this while the CPU computes something else |

#### `[logging]`

| Key | Default | Notes |
|---|---|---|
| `level` | `INFO` | Log level: DEBUG, INFO, WARNING, ERROR, CRITICAL |
| `console` | `true` | Enable console output |
| `console_level` | `INFO` | Console log level (can differ from file) |
| `file` | `~/.dpc/logs/dpc-client.log` | Log file path |
| `max_bytes` | `10485760` | Max bytes per log file before rotation (10MB) |
| `backup_count` | `5` | Number of backup log files to keep |

#### `[logging.modules]`

| Key | Default | Notes |
|---|---|---|
| `httpcore` | `WARNING` |  |
| `httpx` | `WARNING` |  |
| `anthropic` | `WARNING` |  |
| `telegram.ext.Application` | `INFO` |  |
| `openai` | `WARNING` |  |

#### `[memory]`

| Key | Default | Notes |
|---|---|---|
| `embedding_device` | `auto` | Where the embedding model (indexing, Active Recall) runs for every agent: auto, cpu, cuda or mps. auto = cuda, then mps, then cpu; any other value is used as is. One setting for the whole node — the per-profile copies were migrated here once and retired |
| `idle_unload_s` | `300` | Unload the embedding model (frees RAM/VRAM) after this many idle seconds; 0 = never |

#### `[music]`

| Key | Default | Notes |
|---|---|---|
| `poll_interval_s` | `60` | How often the music library re-reads its watched folders, in seconds (ADR-051; polling, no OS file events) |
| `stream_port` | `9996` | The loopback port the player reads track bytes from (ADR-051 N8, 127.0.0.1 only, token-guarded). The app's CSP media-src names 9996, so another port also needs tauri.conf.json changed and the app rebuilt |
| `stream_ranges_linux` | `true` | Whether the Linux player asks the track stream for HTTP Range (true, default) or a plain whole-file 200 (false). Range since 2026-12-12: a 51 MB 24-bit FLAC did not play on Linux without it, and with it the duration and forward seeks were right (Mike, DPC Project #116, #122); false is the older mode. Windows and macOS always use Range |
| `peer_result_hold_h` | `24` | Hours a peer's music call stays held on this node once it is no longer running (ADR-054 D5, D7): an output the peer did not take, or a failure, so the same request is answered again and never run twice. A positive number; a bad value falls back to 24 with a warning |
| `lrclib_enabled` | `true` | Allow the explicit "Find on LRCLIB" lookup (sends artist, title, album and duration to lrclib.net); false hides it. The automatic lyrics chain never goes online |
| `default_engine` | `yue2` | Default music generation engine for new jobs (yue2 or acestep) |
| `auto_align_lyrics` | `true` | Align generated vocal takes' known lyrics to audio, on the transcriber [music] lyrics_transcriber names: GigaAM v4 on audio.cpp when chosen and able (Russian and English lyrics), else local Whisper when available (writes synced .lrc + library lyrics) |
| `lyrics_transcriber` | `whisper` | What the music player's lyrics Transcribe recognises the words with: whisper (the voice provider, today's path), qwen3_asr (Qwen3-ASR on audio.cpp) or gigaam_asr (GigaAM v4 on audio.cpp, Russian and English). With qwen3_asr or gigaam_asr the track's vocals are separated first (Mel-Band RoFormer on audio.cpp), and a missing server or package is a refusal, never a Whisper run behind your back. With gigaam_asr, Align, Auto-align and same-style's section words and takes also hear on GigaAM (word times, Russian and English lyrics only; another language, a missing package, or a model that answers a text with no word times goes to Whisper as before, and a silent answer is `no_speech`); qwen3_asr never serves them (its word times need a forced aligner). Read at every call; it governs only the player's lyrics, not chat or voice transcription. Stays whisper until DPC installs the audio.cpp server itself; then the default becomes qwen3_asr |
| `acestep_binary` | *(empty)* | The acestep.cpp server DPC starts for music jobs (ADR-051 D30). Empty = <DPC home>/engines/acestep.cpp/build/ace-server(.exe), or the first one found a few folders down in that build folder |
| `acestep_models_dir` | *(empty)* | The ACE-Step GGUF folder. Empty = <DPC home>/models/music/ace-step. Needs acestep-5Hz-lm-4B-Q8_0, acestep-v15-turbo-Q8_0, Qwen3-Embedding-0.6B-Q8_0 and vae-BF16 (.gguf) |
| `acestep_port` | `9995` | The loopback port of the acestep.cpp server (always 127.0.0.1). 0 = a free port at each start |
| `acestep_idle_stop_s` | `300` | Stop the acestep.cpp server after this many idle seconds to free the GPU card; 0 = as soon as a job ends |
| `acestep_device` | *(empty)* | Passed to acestep.cpp as --device (CUDA0, Vulkan0, MTL0, CPU). Empty = the engine picks the best device |
| `yue2_binary` | *(empty)* | The yue2.cpp server DPC starts for music jobs, the default engine (ADR-051 D35). Empty = <DPC home>/engines/yue2.cpp/build/yue-server(.exe), or the first one found a few folders down |
| `yue2_models_dir` | *(empty)* | The YuE2 weights folder. Empty = <DPC home>/models/music/yue2. Needs serveurperso/YuE2-3B-Q8_0.gguf and serveurperso/YuE2-Vae-F32.gguf |
| `yue2_backbone` | `stock` | The backbone a start by hand loads: stock (rs-tw was retired; old records keep it). A job names its own |
| `yue2_port` | `9994` | The loopback port of the yue2.cpp server (always 127.0.0.1). 0 = a free port at each start |
| `yue2_idle_stop_s` | `300` | Stop the yue2.cpp server after this many idle seconds to free the GPU card; 0 = as soon as a job ends |
| `yue2_adapters_dir` | *(empty)* | The LoRA adapters folder (one level: .safetensors files, or folders holding one). Empty = <yue2_models_dir>/loras/ruach-voices/voices. DPC splits each into music and sound halves under <yue2_models_dir>/loras/.split (yue2.cpp) and .split-audiocpp (audio.cpp) |
| `yue2_instrumental_adapter` | *(empty)* | The adapter an Instrumental job on YuE2 runs with (a name in the adapters folder or <yue2_models_dir>/loras, read after it). Empty = YuE2-instrumental-cot-full-loras; none = no adapter. Without it Instrumental jobs go to acestep.cpp |
| `yue2_device` | *(empty)* | Passed to yue2.cpp as --device (CUDA0, Vulkan0, MTL0, CPU). Empty = the engine picks the best device |
| `yue2_max_seq` | `0` | Passed as --max-seq when above 0 (KV cache size; less VRAM, shorter songs). 0 = the model context |
| `audiocpp_binary` | *(empty)* | The audio.cpp server (audiocpp_server) DPC starts (ADR-058), with model management off (its packages are registered at each start). Empty = the build DPC downloads after consent, <DPC home>/bin/audio.cpp/<tag>/<platform>/audiocpp_server(.exe); another path is an override, logged once and never replaced |
| `audiocpp_port` | `9993` | The loopback port of the audio.cpp server (always 127.0.0.1). 0 = a free port at each start |
| `audiocpp_idle_stop_s` | `300` | Stop the audio.cpp server after this many idle seconds; letting go of the card unloads its model earlier. 0 = as soon as a job ends |
| `audiocpp_models_dir` | *(empty)* | The audio.cpp model packages folder, one folder per package (the server's models_root). Empty = <DPC home>/models/audio-cpp. Vocal separation runs on audio.cpp when the chosen Mel-Band RoFormer package is in it and vocal_separator_device is not cpu, else on the Python venv (vocal_separator_*); the song engine acemusic is offered when the chosen ACE Music package is |
| `audiocpp_mel_band_roformer_precision` | `f16` | The Mel-Band RoFormer package audio.cpp separates vocals with: f16 (456.5 MB, peak VRAM 1.75 GiB measured) or q8_0 (251.7 MB, VRAM unmeasured). Read at every job; downloaded with its Download button in the Music Player's engine settings |
| `audiocpp_ace_music_precision` | `q8_0` | The ACE Music V1 Flash package audio.cpp makes songs with: q4_0 (4.89 GB, VRAM unmeasured), q8_0 (6.77 GB, peak VRAM 9.3 GiB for 60 s) or f16 (10.30 GB, VRAM unmeasured). Read at every job; downloaded with its Download button in the Music Player's engine settings |
| `audiocpp_ace_step_precision` | `bf16` | The ACE-Step 1.5 Turbo package audio.cpp makes songs, covers and region edits with instead of acestep.cpp: bf16 (10.09 GB, VRAM unmeasured) or q8_0 (6.19 GB, VRAM unmeasured; audio.cpp grades its Q8_0 planner as one whose sampling can fail). Read at every job; downloaded with its Download button in the Music Player's engine settings |
| `audiocpp_qwen3_asr_precision` | `q8_0` | The Qwen3-ASR 1.7B package audio.cpp recognises speech with: q8_0 (2.47 GB, VRAM unmeasured) or f16 (4.09 GB, VRAM unmeasured). Downloaded with its Download button in the Music Player's engine settings; the lyrics' Transcribe runs on it when [music] lyrics_transcriber says so |
| `audiocpp_gigaam_asr_precision` | `f16` | The GigaAM v4 package audio.cpp recognises speech with: f16 (489.3 MB, VRAM unmeasured) or q8_0 (270.9 MB, VRAM unmeasured). Downloaded with its Download button in the Music Player's engine settings; the lyrics' Transcribe runs on it when [music] lyrics_transcriber says so |
| `audiocpp_yue2_precision` | `q8_0` | The precision of the YuE2 packages audio.cpp makes songs with (backbones rs-ftw-4.6b-v2 and rs-ftw-4.6b): q8_0 (5.60 GB, peak VRAM 6.3 GiB for 60 s with v2) or bf16 (9.54 GB, VRAM unmeasured). Read at every job; downloaded with its Download button in the Music Player's engine settings |
| `agent_queue_max` | `2` | An agent's music jobs queued or running at once, read at every propose |
| `turn_jobs_max` | `1` | An agent's music jobs per turn, read at every propose |
| `describe_alias` | `auto` | The provider that describes a same-style song's source (auto = Music Flamingo 2601 on audio.cpp when its server and package are here and usable, else music_flamingo when loaded; audiocpp = audio.cpp only, never an alias in its place; none = off; or a provider alias) |
| `export_dir` | *(empty)* | The MP3/Opus export root. Empty = <DPC home>/exports/music; an absolute path, never a filesystem root |
| `vocal_separator_python` | *(empty)* | The Python executable inside the isolated vocal-separator venv. Empty = <DPC home>/engines/vocal-separator/.venv/(Scripts/python.exe\|bin/python) |
| `vocal_separator_models_dir` | *(empty)* | The Mel-Band RoFormer checkpoint folder. Empty = <DPC home>/models/music/vocal-separator |
| `vocal_separator_device` | `auto` | Vocal separation device: auto, cuda, mps, or cpu. auto/cuda/mps run it on audio.cpp (on the card) when its Mel-Band RoFormer package is here, else on the Python venv at this device; cpu always runs it on the Python venv (no card lease) and refuses the job when the venv is not installed |

#### `[oauth]`

| Key | Default | Notes |
|---|---|---|
| `callback_port` | `8080` |  |
| `callback_host` | `127.0.0.1` |  |
| `default_provider` | `google` |  |

#### `[p2p]`

| Key | Default | Notes |
|---|---|---|
| `listen_port` | `8888` |  |
| `listen_host` | `dual` | dual-stack (IPv4 + IPv6), can be "0.0.0.0" (IPv4 only) or "::" (IPv6 only) |
| `connection_timeout` | `30` | Connection establishment timeout in seconds |
| `auto_connect_node_groups` | `true` | Auto-connect to firewall node group members on startup |
| `auto_connect_delay` | `5` | Seconds to wait before attempting (let DHT bootstrap) |

#### `[relay]`

| Key | Default | Notes |
|---|---|---|
| `enabled` | `true` | Enable relay client mode |
| `volunteer` | `false` | Volunteer this node as relay (opt-in) |
| `max_peers` | `10` | Max concurrent relay sessions (server mode) |
| `bandwidth_limit_mbps` | `10.0` | Bandwidth limit for relaying |

#### `[system]`

| Key | Default | Notes |
|---|---|---|
| `auto_collect_device_info` | `true` | Automatically collect device/system info for AI context |
| `collect_ai_models` | `false` | Collect locally available AI models (opt-in for compute-sharing) |
| `shell_memory_limit_mb` | `8192` | Memory ceiling for an agent command and everything it started, summed, in MB; 0 = off. Read at each command, no restart; DPC_SHELL_MEMORY_LIMIT_MB overrides it |

#### `[telegram]`

| Key | Default | Notes |
|---|---|---|
| `enabled` | `false` | Enable Telegram bot integration (v0.14.0+) |
| `bot_token` | *(empty)* | Bot token from @BotFather |
| `allowed_chat_ids` | `[]` | JSON array of whitelisted chat IDs (private access) |
| `use_webhook` | `false` | Use webhook mode (true) or polling mode (false) |
| `webhook_url` | *(empty)* | Public URL for webhook (production) |
| `webhook_port` | `8443` | Local port for webhook server |
| `owner_contact` | *(empty)* | Bot owner contact info (shown to unauthorized users) |
| `access_denied_message` | *(empty)* | Custom access denied message (optional) |
| `transcription_enabled` | `true` | Auto-transcribe Telegram voice messages (uses default voice provider) |
| `bridge_to_p2p` | `false` | Forward Telegram messages to P2P peers (see NOTE below) |
| `conversation_links` | `{}` | JSON map of telegram_chat_id -> conversation_id |
| `last_update_id` | `{}` | Track last processed update_id per chat (JSON object) |

#### `[turn]`

| Key | Default | Notes |
|---|---|---|
| `username` | *(empty)* | Leave empty or set via environment variable DPC_TURN_USERNAME |
| `credential` | *(empty)* | Leave empty or set via environment variable DPC_TURN_CREDENTIAL |
| `servers` | *(empty)* | Your provider's TURN/STUN URLs; used only when username/credential are set |
| `fallback_servers` | *(empty)* | A public relay, if you accept that your traffic passes through it |
| `fallback_username` | *(empty)* |  |
| `fallback_credential` | *(empty)* |  |

#### `[vision]`

| Key | Default | Notes |
|---|---|---|
| `max_image_size_mb` | `5` | Maximum image size in MB (clipboard paste and uploads) |

#### `[voice_messages]`

| Key | Default | Notes |
|---|---|---|
| `max_duration_seconds` | `300` | Maximum recording duration in seconds (5 minutes) |
| `max_size_mb` | `10` | Maximum voice message file size in MB |
| `mime_types` | `audio/webm,audio/opus,audio/ogg,audio/mp4,audio/mpeg,audio/wav` | Supported audio formats (includes WAV for Tauri/Rust backend) |
| `default_sample_rate` | `48000` | Default sample rate in Hz (48kHz for quality) |
| `default_channels` | `1` | Default audio channels (1 = mono, 2 = stereo) |
| `default_codec` | `opus` | Default audio codec (opus for web compatibility) |
| `auto_transcribe` | `true` | Node-wide auto-transcribe switch; false lets Whisper be unloaded whatever a conversation's own setting says |

#### `[voice_transcription]`

| Key | Default | Notes |
|---|---|---|
| `enabled` | `true` | Enable auto-transcription of received voice messages (v0.13.2+) |
| `sender_transcribes` | `false` | Should sender transcribe their own voice messages |
| `recipient_delay_seconds` | `3` | Wait N seconds before recipients attempt transcription (coordination) |
| `timeout_seconds` | `240` | Max wait time for peer's transcription before trying locally (increased to 240s for cold model loads that take 180+s) |
| `provider_priority` | `whisper-large-v3-turbo,whisper-medium,whisper-small,openai` | Comma-separated provider priority (aliases from providers.json) |
| `show_transcriber_name` | `false` | Show who transcribed the message in UI |
| `cache_transcriptions` | `true` | Cache transcriptions in memory |
| `fallback_to_openai` | `true` | Fallback to OpenAI API if local Whisper unavailable |

#### `[webrtc]`

| Key | Default | Notes |
|---|---|---|
| `stun_servers` | `stun:stun.l.google.com:19302,stun:stun1.l.google.com:19302,stun:global.stun.twilio.com:3478,stun:stun.rtc.yandex.net:3478,stun:74.125.250.129:19302,stun:74.125.250.127:19302` |  |

<!-- END GENERATED CONFIG REFERENCE -->

### Notes that do not belong to a single key

**The gateway has no image cap of its own:** an image at either door is bounded
by `[vision] max_image_size_mb`, the same setting the P2P door enforces.

**Voice transcription caps in duration mode:** when `[local_transcription] max_duration_seconds`
is set (`0` or positive seconds), local Whisper checks audio duration (falling back to
`[local_transcription] max_file_size_mb` only when duration cannot be probed), while
`[voice_messages] max_size_mb` (10 MB by default) still applies on the remote/OpenAI path
(`openai` / `openai_compatible`, including fallback). When `max_duration_seconds` is empty,
`[voice_messages] max_size_mb` bounds the voice transcription request before provider routing.

**Voice transcription on audio.cpp (`local_whisper`, Mike's call, team chat 936-942, 2026-12-20):**
the provider type stays `local_whisper`. A call is heard by Whisper large-v3-turbo (Q8_0) on an
`audiocpp_server` of the alias's own when all of these hold: audio.cpp's binary is here
(`[music] audiocpp_binary`, or DPC's own build, below), its package is here and is the pinned one
(download `audiocpp-whisper-large-v3-turbo-models`, repository
`amx-community/whisper-large-v3-turbo-GGUF`, MIT, asked through the consent dialog), ffmpeg is on
`PATH`, the alias's `model` is `openai/whisper-large-v3-turbo`, its device is not `mlx` (nor `auto` on an Apple
Silicon Mac with mlx installed), and the call is not the music player's word-timestamp call. Anything else is today's transformers Whisper, unchanged. The
package has one precision, so no `[music]` key chooses it. The server is separate from the music
server: its own card lease `whisper:<alias>:audio.cpp` (kind `transcription`), its own config, log
(`logs/audiocpp-whisper-<alias>.log`), identity cache and temp folder, and a free port. It is
stopped, not only unloaded, after `[local_transcription] idle_unload_s` without calls (0 = never),
when it yields the card, and on cancel. The CPU twin runs the same server with `--backend cpu` and
holds no lease. The device picks the server's backend: `cpu` is `--backend cpu`, `mps` is Metal, `cuda` the
server's default, and `auto` is Metal on a Mac, the default where an NVIDIA card is seen, else the CPU; on DPC's own
build, a card is Vulkan on Linux and an Intel Mac runs `auto` on the CPU. The lease
declares the package's measured peak (1400 MiB; 1364 MiB measured with the CUDA context), so a voice message is
heard beside a running song when the card holds both and waits for it when it does not. The file goes whole, with no voice-activity detection (Mike's call, team chat 942).
The language is the provider's `language`; `auto` (the default) lets the model detect it, which only
DPC's own audio.cpp build supports. A build that refuses `auto` gets an explanation naming the
cause, and the call is never retried without a language, because that would turn other speech into
an English translation; set a language on the provider (for example `ru`) to use such a build.
Settings audio.cpp's Whisper has no key for send the call to the transformers Whisper with a
WARNING naming the key (once): `task` = `translate`, a `temperature` the person set to anything but `0` (unset,
null and the default `0.7` stay on audio.cpp, which is sent no temperature and decodes greedily, as a `0` makes the
transformers Whisper do), and
`temperature_fallback`, `compression_ratio_threshold`, `logprob_threshold`, `no_speech_threshold`
or `condition_on_prev_tokens` other than their defaults. An answer from the server with no text is an
error, not an empty transcript; a text of nothing is "no speech". When audio.cpp fails at a call (the
server does not start, times out, answers an error or something malformed), its server is stopped and the
call is heard by the transformers Whisper with one WARNING; a cancel, a refusal of the card's line and the
refusal of `auto` stay what they are, and a file ffmpeg cannot convert does not stop the server (on a card,
the lease may still ask the idle server to yield to the transformers model). The voice
settings say which alias is on the transformers Whisper and why (`audiocpp_fallbacks`). Mike's call, team
chat 975.

**DPC's own audio.cpp server (ADR-058):** with `[music] audiocpp_binary` empty, DPC runs the build it
publishes itself, release `v0.9.8-dpc.1` of [mikhashev/audio.cpp](https://github.com/mikhashev/audio.cpp/releases/tag/v0.9.8-dpc.1).
The person installs it with "Download audio.cpp server" in the Music Player's engine settings, beside the audio.cpp
fields: the consent dialog shows the size, the free space and the licence (Apache-2.0), and nothing is fetched before
the person agrees. The archives are checked against a sha256 held in code and installed into
`<DPC home>/bin/audio.cpp/<tag>/<platform>/`. The music engines and the voice transcription run the same server. While it
is missing, a start is refused with that hint, and voice messages stay on the transformers Whisper. A path in
`audiocpp_binary` always wins and is never replaced: clear the field to use DPC's build.

| This machine | Build | Download / on disk | Runs on |
|---|---|---|---|
| Windows x64 | `windows-x64-cuda13.3` and its CUDA runtime | 0.86 / 1.13 GB | CUDA with an NVIDIA card of the RTX 20 series or newer and driver 580 or newer, else the CPU |
| macOS, Apple Silicon | `macos-arm64-metal` | 0.05 / 0.12 GB | Metal. Cross-built, not yet run on a real Mac |
| macOS, Intel | `macos-x64-cpu` | 0.05 / 0.13 GB | the CPU. Built with the instruction set of the build machine, so an older Mac may not run it |
| Linux x64 | `ubuntu-x64-vulkan-portable` | 0.09 / 0.25 GB | Vulkan where an NVIDIA card is seen, else the CPU. Needs glibc 2.38 (Ubuntu 24.04, Debian 13, Fedora 39), `libgomp1`, and for a card `libvulkan1` |

The release has no CUDA server for Linux that runs on an ordinary machine; to use CUDA there, build audio.cpp and
name it in `audiocpp_binary`. Any other machine gets the reason instead of a Download.

**The audio.cpp server's API key (ADR-058):** every `audiocpp_server` DPC starts, the music server and each Whisper server of an alias, runs with a fresh `secrets.token_urlsafe(32)` key made at that start and written as the top-level `api_key` of the JSON config DPC writes for it (never on the command line, which is logged and shown in the process list); every call DPC makes sends `Authorization: Bearer <key>` (`GET /health` needs none). So another local process, or a web page open in a browser (a request with an `Origin` header is refused), cannot use the server. After the start DPC asks `GET /v1/models` with no key once: 401 is the answer of a build that enforces the key (the fork branch `feat/server-api-key`); a 200 is an older build that ignores the field, which gets one WARNING in the log, and the server runs as before. `get_music_engine_status` says which in `server_args.api_key_enforced` (true, false, or null when there is no server up or no answer); the key is in no log, error, record or status.

**The files the audio.cpp server may read:** a request to `audiocpp_server` names files for it to open (`audio`, `source_audio`, `artifacts[].path`, options called `*_file`, `*_path`, `*_dir`, `semantic_prefix_audio`), and with no read folders the server opens any file the process can, so a request that got past the API key could read `node.key`. DPC therefore writes `read_folders` in the config of each server it starts, naming one folder and nothing else: that server's own input folder, `<DPC home>/temp/audio-cpp/` for the music server and `<DPC home>/temp/audio-cpp-whisper-<alias>/` for a Whisper server. DPC never sends a file in place: a track from a music library, a stem, or a voice message in a conversation's folder is first converted by ffmpeg into a WAV in that folder (and a file DPC cuts itself, the same-style section, is written in a scratch folder inside it), so no library, conversation or DPC-home folder is ever opened to the server. Every path in a request is absolute, and DPC refuses before sending a request that names a file outside the folder. The key is written only for a build whose `audiocpp_server --help` lists `--read-folder` (the fork's `feat/server-read-folders`); an earlier build would ignore it, so DPC leaves it out and logs one WARNING per binary saying the server may read any file a request names. `get_music_engine_status` says which in `server_args.read_folders_enforced` (true when a post-start probe naming a nonexistent file outside the input folder returned 400 with the refusal phrase, false when the build lacks `--read-folder` or did not reject the probe, or null before a start has probed it; builds without `--read-folder` are never sent the probe so they never load a model).

**Background model child (`[background_models]` and per-provider `local_whisper` timeouts):**
`[background_models] model_child` defaults to `false` (keep the in-process
path unless enabled in `config.ini` or Sidebar -> Background Models). When enabled,
`[background_models] whisper_idle_s` (`30` s by default, `0` = never) controls idle child
exit for both the Whisper alias child and its CPU twin unless `cpu_idle_unload_s` is set on
the provider entry in `providers.json`. Per-provider child RPC timeouts can be overridden
on a `local_whisper` entry with `load_timeout_s` (default `300` s, minimum `1` s) and
`transcribe_timeout_s` (default `max(600.0, audio_s * 6.0 + 300.0)` s, minimum `1` s).

The same switch moves GLiNER, the knowledge graph's entity model (ADR-055 S3). Small work
runs in a CPU child started with the card hidden (`CUDA_VISIBLE_DEVICES=-1`), which exits
after `[background_models] gliner_idle_s` seconds without calls (`30` by default, `0` =
never); `[knowledge_graph] gliner_idle_unload_s` then applies only to the in-process path. A
sleep pass large enough to repay a card child's start (about 9.5 s, counted on top of the 10 s
of CPU work a stint needs) takes GLiNER's card lease and starts a card child, which exits when
the pass ends or when an owner's request waits for the card. `[knowledge_graph] gliner_device`
keeps its meaning: `cpu` never asks for the card. A child that dies is logged at WARNING and
started again on the next text; after three deaths in ten minutes it is paused for ten minutes
and the UI shows a notice. Turning the switch off stops the children once the pass in flight
ends.

The same switch moves the embedding model (bge-m3) behind agent memory, retrieval and Active
Recall (ADR-055 S4). The disk cache and the known vector width stay in the backend, so a cached
query starts no child. A miss runs in a steady child started with the card hidden (on the CPU,
or on MPS where `auto` finds it), which exits after `[background_models] embedding_idle_s`
seconds without calls (`30` by default, `0` = never); `[memory] idle_unload_s` then applies only
to the in-process path. A query goes ahead of bulk work: an index pass sends its texts a few at
a time, so a chat turn waits for one of those requests at most, and Active Recall keeps its 10 s
bound on a cold child. An index pass large enough to repay a card child's start (about 6 s,
counted on top of the 10 s of CPU work a stint needs) takes the embedding model's card lease
and starts a card child, which exits when the pass ends or when an owner's request waits for
the card. `[memory] embedding_device` keeps its meaning. A child that dies is logged at WARNING
and started again on the next call; a model not on disk opens the download consent without
starting a child.

**ComfyUI (`[comfyui]`, Sidebar -> Background Models -> ComfyUI):** `api_url` is this node's
ComfyUI server (`http://127.0.0.1:8188` by default; `DPC_COMFYUI_API_URL` overrides it). Every
`comfyui_*` agent tool speaks to it when the call names no `api_url`, so an instance on another
port is set here once, not passed on every call (Mike, DPC Project #173: no address is
hardcoded; the code's constant is only this documented default). A tool that cannot reach it
answers with an error the agent loop marks as one. While `queue_poll_s` is above 0 (`5` s by
default) and the address is on this machine, DPC reads ComfyUI's `/queue` every that many
seconds; a job there that DPC did not submit (an agent's own script, curl, ComfyUI's own page)
makes ComfyUI a busy holder of the card in DPC's card queue, shown on the Agent map's card
queue as ComfyUI with "N jobs not queued through DPC", so a local model start waits for it or is refused
instead of loading on top. DPC cannot stop such jobs; when none is left, the hold ends and
`idle_unload_s` applies as after DPC's own jobs (Mike, DPC Project #182). All three keys are
read at their next use, without a restart.

**The ComfyUI DPC starts itself (`install_dir`, `python`, `extra_args`; ADR-057 D1):** with
`install_dir` (ComfyUI's folder, the one holding `main.py`) and `python` (the interpreter of
ComfyUI's own venv or embedded Python) both set, and `api_url` an `http://` address on
`127.0.0.1` or `localhost`, DPC starts ComfyUI on the first ComfyUI call of an agent that finds
nothing answering there, with no approval: `<python> <install_dir>/main.py --listen 127.0.0.1
--port <the port of api_url> <extra_args>`. `extra_args` is split like a command line (quotes
group, a backslash is kept) and may not carry `--listen` or `--port`, which DPC passes itself; a
save of a folder without `main.py`, an interpreter that is not a file, one of `install_dir` and
`python` without the other, or such an argument is refused and writes nothing. An install that is
half there all the same (a key set by hand, a path moved) starts nothing: DPC uses a ComfyUI that
answers at the address, as before, and says why in the log. The tool does not wait for the start: its job waits in DPC's queue
as "ComfyUI is starting" and runs once ComfyUI answers. After `idle_unload_s` with no job of
DPC's left (a batch's next item included) and ComfyUI's own `/queue` empty, DPC stops the process
instead of `POST /free`, and the next job starts it again; 0 = never. The process is the
registry subsystem `comfyui_server`, logs to `<DPC home>/logs/comfyui-server.log`, and is stopped
with the music engines' 15 s grace at a backend stop and by the Agent map's Kill, also while it
is still starting. A ComfyUI already answering that DPC did not start is adopted: used, never
stopped, its idle stays `POST /free`, and while its port stays bound a slow answer does not fail a
job. One of this install that an agent started through `run_shell` and that holds (or by its
`--port` will hold) the configured port is not adopted: DPC kills that ComfyUI and what it
started, not the rest of the agent's command, and starts its own, since a backend restart would
kill it mid-render. With `install_dir` and `python`
empty (the default) DPC starts nothing and the tools behave as before.

*Anything written between the markers above is replaced by
`tools/config_reference.py`, which builds the tables from the inline comments in
`settings.py`. Prose about one key goes in that comment; prose about more than
one goes here, below the markers, or the next regeneration deletes it silently —
which is how the paragraph above was lost once already.*

## Using Environment Variables

Environment variables override config file settings and are useful for:
- Docker deployments
- CI/CD pipelines
- Testing different configurations
- Keeping sensitive settings out of version control

### Naming Convention

Environment variables follow this pattern:
```
DPC_<SECTION>_<KEY>
```

All uppercase, sections and keys separated by underscores.

### Examples

**Linux/Mac:**
```bash
export DPC_HUB_URL=https://hub.example.com
export DPC_OAUTH_CALLBACK_PORT=8080
export DPC_P2P_LISTEN_PORT=8888
```

**Windows (PowerShell):**
```powershell
$env:DPC_HUB_URL="https://hub.example.com"
$env:DPC_OAUTH_CALLBACK_PORT="8080"
$env:DPC_P2P_LISTEN_PORT="8888"
```

**Windows (CMD):**
```cmd
set DPC_HUB_URL=https://hub.example.com
set DPC_OAUTH_CALLBACK_PORT=8080
set DPC_P2P_LISTEN_PORT=8888
```

**Docker:**
```yaml
services:
  dpc-client:
    image: dpc-client:latest
    environment:
      - DPC_HUB_URL=https://hub.example.com
      - DPC_OAUTH_CALLBACK_PORT=8080
```

---

## Common Configuration Scenarios

### Scenario 1: Development (Default)

**Use case:** Testing on localhost with local Hub

```ini
[hub]
url = http://localhost:8000
auto_connect = true
```

No additional configuration needed.

---

### Scenario 2: Production Deployment

**Use case:** Connect to production Hub with custom settings

**Option A: Config File**
```ini
[hub]
url = https://hub.production.com
auto_connect = true

[p2p]
listen_port = 9000
listen_host = 0.0.0.0
```

**Option B: Environment Variables**
```bash
export DPC_HUB_URL=https://hub.production.com
export DPC_P2P_LISTEN_PORT=9000
```

---

### Scenario 3: Behind Corporate Firewall

**Use case:** Restricted network, custom ports

```ini
[hub]
url = https://internal-hub.corp.com:8443
auto_connect = true

[oauth]
callback_port = 9080

[p2p]
listen_port = 9888
```

---

### Scenario 4: Multi-Instance Testing

**Use case:** Run multiple clients on same machine

**Client 1:**
```bash
export DPC_OAUTH_CALLBACK_PORT=8080
export DPC_P2P_LISTEN_PORT=8888
export DPC_API_PORT=9999
```

**Client 2:**
```bash
export DPC_OAUTH_CALLBACK_PORT=8081
export DPC_P2P_LISTEN_PORT=8889
export DPC_API_PORT=9998
```

---

### Scenario 5: Docker Deployment

**docker-compose.yml:**
```yaml
version: '3.8'

services:
  dpc-client:
    build: ./dpc-client
    environment:
      - DPC_HUB_URL=${HUB_URL:-http://localhost:8000}
      - DPC_P2P_LISTEN_PORT=8888
      - DPC_API_PORT=9999
    ports:
      - "8888:8888"
      - "9999:9999"
    volumes:
      - dpc-data:/root/.dpc

volumes:
  dpc-data:
```

**.env file:**
```bash
HUB_URL=https://hub.production.com
```

---

## Configuration Migration

### Automatic Migration

DPC-Client automatically migrates old configuration formats:

**Old format (invalid):**
```
url = https://hub.example.com
```

**New format (migrated automatically):**
```ini
[hub]
url = https://hub.example.com
auto_connect = true
...
```

### What actually happens

1. **Backup:** the old file is copied to `config.ini.bak`
2. **Recreation:** a fresh config is written from the built-in defaults

That is the whole of it (`settings.py`, `_recreate_config_with_backup` →
`_create_default_config`). **Nothing is carried over.** In particular your Hub URL is
*not* extracted and *not* preserved — the new file gets `url = http://localhost:8000`
like any fresh install.

**Copy your Hub URL out of `config.ini.bak` and put it back by hand** after the client
recreates the file. Same for anything else you had customised: the backup is the only
copy.

---

## Troubleshooting

### Issue: "File contains no section headers"

**Cause:** old configuration format (no `[section]` headers)
**Solution:** the client backs the file up to `config.ini.bak` and writes a fresh
default — it does not migrate your values. Recover them from the backup, or fix the
file by hand first:

```ini
# Add [hub] section header
[hub]
url = your-hub-url
```

### Issue: Port already in use

**Error:** `Address already in use`
**Solution:** Change port in config or via environment variable

```bash
export DPC_OAUTH_CALLBACK_PORT=8081
export DPC_P2P_LISTEN_PORT=8889
export DPC_API_PORT=9998
```

### Issue: Can't connect to Hub

**Symptoms:** Connection timeout, refused
**Solutions:**
1. Check Hub URL is correct
2. Verify Hub is running: `curl https://your-hub-url/health`
3. Check firewall allows outbound HTTPS
4. Verify DNS resolution

### Issue: Config not taking effect

**Solution:** Check precedence - environment variables override config file

```bash
# Check what's actually being used
echo $DPC_HUB_URL

# Unset if needed
unset DPC_HUB_URL
```

---

## Advanced Topics

### Programmatic Configuration

For advanced use cases, you can access settings in code:

```python
from pathlib import Path
from dpc_client_core.settings import Settings

# Load settings
settings = Settings(Path.home() / ".dpc")

# Get values
hub_url = settings.get_hub_url()
oauth_port = settings.get_oauth_callback_port()

# Set values (writes to config file)
settings.set('hub', 'url', 'https://new-hub.com')
settings.reload()
```

### Custom Settings

While not officially supported, you can add custom sections:

```ini
[custom]
my_setting = my_value
```

Access via:
```python
value = settings.get('custom', 'my_setting')
```

---

## Security Considerations

### Sensitive Data

- **DO NOT** commit `config.ini` with production credentials to version control
- Use environment variables for sensitive settings
- Consider using secret management tools (Vault, AWS Secrets Manager)

### Recommended `.gitignore` Entry

```gitignore
# DPC Client configuration
.dpc/config.ini
.dpc/config.ini.bak
.dpc/node.key
.dpc/*.json
```

### Permissions

Ensure config file has appropriate permissions:

```bash
# Linux/Mac
chmod 600 ~/.dpc/config.ini

# Only owner can read/write
```

---

## Reference: Environment Variables

**Every key in every section has one.** The name is built mechanically —
`DPC_<SECTION>_<KEY>`, upper case — so all 167 keys in the reference above can be set
from the environment without appearing in any list. That includes the secrets this page
tells you to keep out of version control: `DPC_TELEGRAM_BOT_TOKEN`, `DPC_TURN_USERNAME`,
`DPC_TURN_CREDENTIAL`.

An environment variable wins over the config file (see the hierarchy at the top).

The eight most commonly used:

| Variable | Section | Key | Default |
|----------|---------|-----|---------|
| `DPC_HUB_URL` | hub | url | `http://localhost:8000` |
| `DPC_HUB_AUTO_CONNECT` | hub | auto_connect | `false` |
| `DPC_OAUTH_CALLBACK_PORT` | oauth | callback_port | `8080` |
| `DPC_OAUTH_CALLBACK_HOST` | oauth | callback_host | `127.0.0.1` |
| `DPC_P2P_LISTEN_PORT` | p2p | listen_port | `8888` |
| `DPC_P2P_LISTEN_HOST` | p2p | listen_host | `dual` |
| `DPC_API_PORT` | api | port | `9999` |
| `DPC_API_HOST` | api | host | `127.0.0.1` |

### Native thread-cap defaults (`run_service.py`)

Before importing native ML, BLAS, or tokenizer libraries, `dpc-client/core/run_service.py`
(`configure_native_thread_limits`) sets conservative process defaults via `os.environ.setdefault`
(so any value already exported in the environment still wins):

| Variable | Default | Notes |
|----------|---------|-------|
| `OPENBLAS_NUM_THREADS` | `1` | Keeps OpenBLAS single-threaded |
| `NUMEXPR_NUM_THREADS` | `1` | Keeps NumExpr single-threaded |
| `OMP_NUM_THREADS` | `min(16, max(1, (os.cpu_count() or 4) // 2))` | Physical-core proxy capped at 16 for OpenMP pools |
| `TOKENIZERS_PARALLELISM` | `false` | Suppresses HuggingFace tokenizer fork parallelism |

---

## The Ollama daemon's own environment (not DPC's, and DPC cannot set it)

If you run local models through Ollama, three settings that live **outside DPC entirely**
change how long your agents wait. DPC does not write them, does not read them, and cannot
tell you they are missing — they belong to the Ollama service, and every user sets them by
hand, once, per machine. They are listed here because the numbers below were measured on a
working install and are the difference between a four-second turn and a four-minute one.

| Variable | Suggested value | What it does |
|----------|-----------------|--------------|
| `LLAMA_ARG_CACHE_RAM` | see the table below | Prompt-cache ceiling **in MiB** (`-1` unlimited, `0` disabled). Default is `8192`. |
| `OLLAMA_FLASH_ATTENTION` | `1` | Flash attention; required before the KV cache can be quantised. |
| `OLLAMA_KV_CACHE_TYPE` | `q8_0` | KV cache type. Halves KV memory against the `f16` default. |

**Why `LLAMA_ARG_CACHE_RAM` matters most.** `llama-server` keeps the KV state of past
conversations so a request whose prefix it has already seen skips the prefill. One agent's
entry measures 1.8–7.2 GiB (median 5.2), so the 8 GiB default holds about **one and a
half** of them: on a machine running several agents the cache evicts constantly — 36
evictions in 26 hours on the reference box — and each eviction costs that agent a full
re-prefill on its next turn: 60–100 s at 60K tokens, 293 s measured at 164K. The cost is
**system RAM, not VRAM**, and it is a ceiling rather than a reservation — memory is used
only as entries accumulate.

### How large to make it

The value is not "as much as possible". Everything else on the machine has to fit
alongside it: the OS, a browser or IDE, DPC itself with its agents, `bge-m3` when memory
indexing runs, and Whisper when a voice message arrives. Whisper is the one that catches
people out — it appears only while transcribing, which is exactly when the cache is
already full.

| Installed RAM | `LLAMA_ARG_CACHE_RAM` | Roughly holds |
|---------------|----------------------|---------------|
| 8 GB          | `0` (disable)        | nothing — the cache would push the machine into swap |
| 16 GB         | `4096`               | less than one long conversation |
| 24 GB         | `6144`               | about one |
| 32 GB         | `10240`              | two |
| 48 GB         | `16384`              | three |
| 64 GB         | `24576`              | four to five (the reference box) |
| 96 GB or more | `32768`              | six or more |

The table is a quarter of installed RAM at the small end and rises to about a third on
large machines, so a small node gets the *smaller* share — the opposite of what a flat
percentage or a fixed reserve produces. If the machine starts swapping after a heavy
session, halve the value; **slow is cheaper than swapping**, and `0` is a legitimate
setting on a machine that cannot spare the memory.

Two caveats worth reading before quoting the "holds N conversations" column:

- **It depends on the KV cache type.** Entry sizes above were measured with
  `OLLAMA_KV_CACHE_TYPE=q8_0`. A smaller KV type halves the entries, so the same ceiling
  holds twice as many; a larger one does the reverse.
- **Nothing measures this for you.** DPC's device context records how much RAM is
  *installed* (`hardware.memory.ram_gb`) and not how much is free — the `free_gb` in that
  file is disk. The variable is also read only when Ollama starts, so there is no runtime
  adjustment to be had: pick a value for the machine, set it once, and watch for swapping.

**Setting it (Windows).** Ollama passes its own environment to the `llama-server` child, so
a user-scope variable is enough — but the tray app inherits the environment it was
*started* with, so a new terminal will not do: quit Ollama from the tray and start it
again.

```powershell
[Environment]::SetEnvironmentVariable('LLAMA_ARG_CACHE_RAM','24576','User')
# then: Ollama tray icon → Quit → launch Ollama again
```

On Linux/macOS put it where the service reads its environment
(`systemctl edit ollama.service` → `Environment="LLAMA_ARG_CACHE_RAM=24576"`, or
`launchctl setenv`), then restart the service.

**Checking that it took.** In the Ollama server log
(`%LOCALAPPDATA%\Ollama\server.log` on Windows, `journalctl -u ollama` on Linux):

```
srv    load_model: prompt cache is enabled, size limit: 24576 MiB
```

If it still says `8192`, the variable did not reach the child — the value format is not the
suspect, it is a plain integer. The second signal, over the following day, is the count of
`making room for prompt cache entry, removing oldest entry` lines, which should fall.

> These are stopgaps for the Ollama path. When DPC runs its own inference server
> (ADR-040 Stage 2) it passes the equivalent flags itself and this section stops being
> the user's problem.

---

## Device Identity and Multi-Device Considerations

### Device-Specific Identity

Each DPC Client device generates a **unique cryptographic identity** on first initialization:

**Identity Files (stored in `~/.dpc/`):**
- `node.key` - RSA private key (2048-bit, unique per device)
- `node.crt` - Self-signed X.509 certificate
- `node.id` - Node identifier (`dpc-node-` followed by 32 hex characters)

**How Node ID is Generated:**
```
1. Generate RSA key pair (2048-bit)
2. Hash public key with SHA256
3. Node ID = "dpc-node-" + first 32 hex characters of hash (dpc_protocol/crypto.py)
```

**Key Characteristics:**
- Each device has a unique node_id derived from its RSA public key
- Private keys never leave the device (security by design)
- Node identities cannot be shared between devices

---

### Single Device Per User (Current Limitation)

**Important:** The current Hub implementation supports **one device per user account**.

When you authenticate with the Hub via OAuth (Google or GitHub), the Hub associates your email address with your device's `node_id`. If you log in from a different device with the same email, the Hub will update the `node_id` to the new device, effectively "orphaning" the previous device.

**Example Scenario:**

```
Device 1 (Laptop):
1. Generate node_id: dpc-node-aaaa1111
2. Login with user@example.com
3. Hub database: {email: "user@example.com", node_id: "dpc-node-aaaa1111"}
4. ✅ Device 1 is registered and connected

Device 2 (Desktop):
1. Generate node_id: dpc-node-bbbb2222 (different device = different keys)
2. Login with user@example.com (same email!)
3. Hub database: {email: "user@example.com", node_id: "dpc-node-bbbb2222"}
4. ✅ Device 2 is now registered
5. ❌ Device 1 is now "orphaned" (node_id no longer matches Hub records)
```

**What This Means:**
- You can only actively use **one device** per email account
- Logging in from a second device will disconnect the first device from Hub services
- Direct P2P connections (TLS) still work between devices (no Hub needed)
- WebRTC connections require Hub signaling, so only the most recently logged-in device can use WebRTC

**Workaround (Development/Testing):**
- Use different email addresses for different devices
- Or use multi-instance testing with different OAuth credentials (see Scenario 4)

**Future Enhancement:**
Multi-device support would require Hub database schema changes to support one-to-many relationships between users and devices. This is not currently implemented.

---

### The owner's own nodes and what an agent says in a group (`privacy_rules.json`)

Three keys in an agent's profile, `agent_profiles.<id>.memory` in `privacy_rules.json`, not in
`config.ini`; `own_node_group` and `include_group_knowledge` are also read from the global
`dpc_agent.memory` ([ADR-048](decisions/048-memory-layer-audience.md); Mike's call, 2026-11-08;
`include_group_knowledge`, [ADR-056](decisions/056-a-groups-approved-knowledge-commit-is-kept-beside-its-history.md), 2026-12-08):

| Key | Default | Meaning |
|---|---|---|
| `layer_audience` | `{"L5": "private", "L6": "private", "EXT": "private"}` | Who sees each memory layer. `private`: the owner's turns only; `shared`: also a group with another person's node, when every node group of the other nodes in it lists the layer by `"memory_layers:<layer>": "allow"` (ADR-049; a node in no node group opens nothing). With the defaults such a group opens no layer (L6 was `shared` until 2026-11-09). A stranger's turn (Telegram other than the owner's private chat, Discord, no source) sees none. L5 includes the agent's `memory/` folder, so with L5 private the agent has no scratchpad, identity or morning brief in such a group. Nothing else in the agent's directory opens to such a group either, whatever the marks: its work folders are the owner's (ADR-048 Amendment 1, 2026-12-09); only the chat's own folder `chats/<conversation_id>/` opens there, for reading and writing (ADR-049). An absent key keeps its default; another key or value is refused on save |
| `own_node_group` | absent | The name of a group in the top-level `node_groups` listing your own other nodes (a Linux box, an old PC). The node's value, `dpc_agent.memory.own_node_group`, holds for every agent without a value of its own; an agent's value **replaces** it for that agent, it does not add to it, and absent or `null` in the profile both take the node's ([ADR-048 Amendment 2](decisions/048-memory-layer-audience.md), Mike's call, 2026-12-13). A chat group of this node and those nodes only counts as you, and a request from one of those nodes is yours: its tool calls run without an approval card (ADR-053), when its post's signature verified. Being in the group grants no file rights. Save refuses a name not in `node_groups`, for the node's value as for a profile's. A broken value fails closed: a profile naming a missing group (a hand edit) gives that agent no own nodes and never falls back to the node's; a node value naming a missing group gives none to the agents that take it. An agent that should treat even your other nodes as foreign names an empty group (say `nobody`). At startup the node logs one line naming its group and how many nodes it holds (a warning when the group is missing), and each agent logs the group it uses, "from the node" or "from its profile", and which chat groups resolve as own (after a change the lines appear on the next start; the next turn already uses the group). The node's group and every agent's group together are the nodes whose 1:1 knowledge proposals count, with no agent profile too; a chat group with no agent of this node is judged by the node's group |
| `include_group_knowledge` | `true` | Whether the owner's turns (the UI, the owner's Telegram chat, an external agent) read the group knowledge of every group whose agents map lists this agent under this node: the knowledge commits each group approved, kept in its own folder (`conversations/<group folder>/knowledge/`). A turn in a group reads that group's knowledge whatever this says, and never another group's. A bool; anything else is refused on save. Read from the profile, then from the global `dpc_agent.memory`. Shown as "Include group knowledge" under Agent Permissions → the agent → Session History. It is not `history.archive_include_groups` ("Include group sessions"), which governs the session archives |

To count the Linux node as yours: Firewall Rules → Node Groups → add a group under any name (say `home-boxes`)
holding its node id, choose "These are my own nodes" on it, and save (or set `"own_node_group": "home-boxes"`
in the `memory` block of the global `dpc_agent` section). Every agent without a value of its own then
counts it. Choosing it on another group moves it; "None of these are my own nodes" removes the key; deleting
a group clears the node's value and every agent's value that names it, with a warning naming those agents. A new
agent takes the node's group: its profile is created without the key. For one agent only, pick another group under Agent Permissions →
the agent → Memory Settings → Own node group (or set `"own_node_group"` in that agent's memory block); its
default, "Node's group (home-boxes)", removes the agent's key. The membership a group reports is not owned by
anyone (GROUP-ROSTER-HAS-NO-OWNER): a member list a peer changed changes the answer.

### OAuth Provider Choice

The `default_provider` configuration (Google vs GitHub) is about **which OAuth account you authenticate with**, not about using multiple devices.

**Configuration:**
```ini
[oauth]
default_provider = github  # or 'google'
```

**What This Controls:**
- Which OAuth provider to use for authentication (Google or GitHub)
- Which email address gets associated with your device's node_id
- You can switch between providers, and the Hub will update the `provider` field

**What This Does NOT Control:**
- Multi-device support (not available in current version)
- Device selection (each device always uses its own `node_id`)

**Example:**
```
Device 1 with node_id "dpc-node-aaaa1111":
- Login with Google → Hub: {email: "user@gmail.com", node_id: "dpc-node-aaaa1111", provider: "google"}
- Later, login with GitHub → Hub: {email: "user@github.com", node_id: "dpc-node-aaaa1111", provider: "github"}

Same device, different OAuth accounts = different Hub user profiles
```

---

## Phase 6: Connection Strategy Configuration (v0.10.0+)

Phase 6 introduces a 6-tier connection fallback hierarchy for near-universal P2P connectivity. This section documents the new configuration options for connection strategies, UDP hole punching, volunteer relays, and gossip protocols.

### Connection Strategy Settings (`[connection]`)

Configure which connection strategies are enabled and their timeouts.

#### `enable_ipv6`
- **Description:** Try IPv6 direct connections (Priority 1)
- **Default:** `true`
- **Values:** `true`, `false`
- **Example:**
  ```ini
  enable_ipv6 = true
  ```

#### `enable_ipv4`
- **Description:** Try IPv4 direct connections (Priority 2)
- **Default:** `true`
- **Values:** `true`, `false`

#### `enable_hub_webrtc`
- **Description:** Try Hub WebRTC with STUN/TURN (Priority 3)
- **Default:** `false` — shipped off since 2026-06-01
- **Values:** `true`, `false`
- **Note:** Requires a Hub connection. Turning it on also means WebRTC will look for a
  TURN relay, and `[turn]` is empty by default — supply your own credentials rather
  than relying on a public relay

#### `enable_hole_punching`
- **Description:** Try DHT-coordinated UDP hole punching (Priority 4)
- **Default:** `false` — experimental, opt-in
- **Values:** `true`, `false`
- **Success Rate:** 60-70% for cone NAT (fails gracefully for symmetric NAT)
- **Note:** discovery runs over the DHT, and `[dht] seed_nodes` is empty by default, so
  turning this on alone is not enough — give the DHT something to bootstrap from first

#### `enable_relays`
- **Description:** Try volunteer relay nodes (Priority 5)
- **Default:** `true`
- **Values:** `true`, `false`
- **Note:** 100% NAT coverage, Hub-independent

#### `enable_gossip`
- **Description:** Use gossip store-and-forward fallback (Priority 6)
- **Default:** `true`
- **Values:** `true`, `false`
- **Note:** Eventual delivery, not real-time

#### Strategy Timeouts

Per-strategy timeout configuration in seconds:

```ini
[connection]
ipv6_timeout = 60          # IPv6 direct: 30s pre-flight + 30s TLS handshake
ipv4_timeout = 60          # IPv4 direct: 30s pre-flight + 30s TLS handshake
webrtc_timeout = 30        # Hub WebRTC timeout
hole_punch_timeout = 15    # UDP hole punching timeout
relay_timeout = 20         # Volunteer relay timeout
gossip_timeout = 5         # Gossip fallback timeout
```

#### `hello_timeout`
- **Description:** Seconds the listener waits for `HELLO` after issuing its
  `HELLO_CHALLENGE`. A peer that completes TLS and then says nothing is hung up on
  when this expires, and the expiry counts as a failed HELLO for the per-address
  rate limiter (10 failures in 300 s close that address silently). The same
  number bounds the TLS handshake before it (`ssl_handshake_timeout`, asyncio's
  own default being 60 s); a socket dropped there never reached the listener and
  is not counted
- **Default:** `10`
- **Note:** ADR-041 D8. Raise it only for peers on very high-latency links; the
  dial side budgets `ipv4_timeout` / `ipv6_timeout` for the whole exchange, so
  this has no reason to be longer than those

#### `max_pending_hellos_per_ip`
- **Description:** Inbound connections one address may hold between accept and
  `HELLO_ACK`. The next one is closed silently, as a rate-limited address is, and
  is not counted as a failed HELLO
- **Default:** `8`
- **Note:** ADR-041 D8. A NAT puts many honest peers behind one address, which is
  why this counts connections *still waiting for HELLO* rather than connections:
  an honest peer holds a slot for one round trip and releases it

#### `max_proved_connections_per_ip`
- **Description:** Inbound direct connections from one address that have passed
  the HELLO identity check and are held at once. A new node id from that address
  past the ceiling is closed after its identity check and before `HELLO_ACK`,
  silently to it and with one INFO line here; it is not counted as a failed HELLO,
  since the peer proved its key. A node that already holds a connection here may
  always replace it, and connections this node dialled are not counted
- **Default:** `8`
- **Note:** This and `max_pending_hellos_per_ip` are two separate limits of 8: one
  on connections still waiting for HELLO, the other on proved connections. A node
  id costs one key pair, so without this one address could hold any number of
  proved connections. It bounds an IPv4 address, not an IPv6 host that can choose
  among many addresses. Read at start-up

#### `link_silence_timeout`
- **Description:** Seconds a direct TLS link to a peer may go without a single
  frame before it is ended. Any frame counts, and a large one counts while it
  arrives. After a third of this with nothing from the peer, `LINK_PING` asks for a
  frame, and again after each further third; the ping interval is derived from this
  key, not set on its own. At the threshold the node logs one WARNING naming it, plus
  one INFO line with the path (both socket ends, who dialled, when the last frame
  came), and ends the link as any lost link ends; the side that dialled redials
- **Default:** `90` (so a `LINK_PING` after 30 s of silence)
- **Note:** DPTP 1.13. Applies only to a peer that advertised `link_ping` in its
  HELLO or HELLO_ACK; an older peer is never pinged and never cut, and TCP
  keepalive stays its only check. Read at start-up

**Example Configuration** — this is what a fresh install writes, so copying it changes
nothing. Two strategies ship off; turn them on deliberately, not by pasting a block.
```ini
[connection]
enable_ipv6 = true
enable_ipv4 = true
enable_hub_webrtc = false     # off by default
enable_hole_punching = false  # off by default, experimental
enable_relays = true
enable_gossip = true

ipv6_timeout = 60
webrtc_timeout = 30
relay_timeout = 20
```

**Disable Specific Strategies:**
```ini
[connection]
# Work only with direct connections and WebRTC (disable Hub-independent fallbacks)
enable_hole_punching = false
enable_relays = false
enable_gossip = false
```

---

### UDP Hole Punching Settings (`[hole_punch]`)

Configure DHT-coordinated UDP hole punching (Priority 4 strategy).

#### `udp_punch_port`
- **Description:** UDP port for hole punching
- **Default:** `8890`
- **Environment Variable:** `DPC_HOLE_PUNCH_UDP_PUNCH_PORT`
- **Example:**
  ```ini
  udp_punch_port = 8890
  ```

#### `nat_detection_enabled`
- **Description:** Detect NAT type (cone vs symmetric)
- **Default:** `true`
- **Values:** `true`, `false`
- **Note:** Automatic NAT type detection helps optimize connection strategy

#### `stun_timeout`
- **Description:** Endpoint discovery timeout in seconds
- **Default:** `5`
- **Note:** Timeout for querying DHT peers for reflexive address

#### `punch_attempts`
- **Description:** Number of punch attempts before giving up
- **Default:** `3`
- **Note:** Higher values increase success rate but add latency

**Example Configuration:**
```ini
[hole_punch]
udp_punch_port = 8890
nat_detection_enabled = true
stun_timeout = 5
punch_attempts = 3
```

#### DTLS encryption

Hole-punched UDP connections are encrypted with DTLS. This shipped in v0.10.1; an
earlier version of this page still warned that the transport was unencrypted and told
you to switch the strategy off for that reason — that reason is gone.

```ini
[hole_punch]
enable_dtls = true            # default
dtls_handshake_timeout = 3    # seconds
dtls_version = 1.2            # 1.2 or 1.3
```

Hole punching itself is still **off by default** (`[connection] enable_hole_punching`),
but because it is experimental and DHT-dependent, not because it is in the clear.

---

### Volunteer Relay Settings (`[relay]`)

Configure volunteer relay functionality (Priority 5 strategy). Relays provide 100% NAT coverage by forwarding encrypted messages between peers.

#### Client Mode Settings

#### `enabled`
- **Description:** Enable relay client mode (use relays for outbound connections)
- **Default:** `true`
- **Values:** `true`, `false`

#### `prefer_region`
- **Description:** Preferred geographic region for relay selection
- **Default:** `global`
- **Values:** `us-west`, `eu-central`, `ap-southeast`, `global`, etc.
- **Note:** Regional relays reduce latency

#### `cache_timeout`
- **Description:** Relay discovery cache timeout in seconds
- **Default:** `300` (5 minutes)
- **Note:** Caching reduces DHT queries

#### Server Mode Settings (Volunteering)

#### `volunteer`
- **Description:** Volunteer this node as relay for others (opt-in)
- **Default:** `false`
- **Values:** `true`, `false`
- **Important:** Requires stable internet connection and firewall configuration

#### `max_peers`
- **Description:** Maximum concurrent relay sessions (server mode)
- **Default:** `10`
- **Note:** Higher values allow helping more peers but consume more bandwidth

#### `bandwidth_limit_mbps`
- **Description:** Bandwidth limit for relaying in Mbps
- **Default:** `10.0`
- **Note:** Prevents relay abuse

#### `region`
- **Description:** Geographic region for relay announcements
- **Default:** `global`
- **Values:** `us-west`, `eu-central`, `ap-southeast`, `global`, etc.

**Example Configuration (Client Mode):**
```ini
[relay]
enabled = true
prefer_region = us-west      # Prefer US West relays
cache_timeout = 300          # 5-minute cache
volunteer = false            # Don't volunteer as relay
```

**Example Configuration (Server Mode - Volunteering):**
```ini
[relay]
enabled = true
volunteer = true             # Volunteer as relay
max_peers = 20               # Support up to 20 concurrent sessions
bandwidth_limit_mbps = 50.0  # 50 Mbps limit
region = eu-central          # Announce in EU Central region
```

**Privacy Note:** Relays forward encrypted payloads only. They cannot decrypt message content but can see:
- Peer node IDs
- Message sizes
- Message timing

---

### Gossip Protocol Settings (`[gossip]`)

Configure epidemic gossip store-and-forward protocol (Priority 6 strategy). Gossip provides eventual message delivery in disaster scenarios.

#### `enabled`
- **Description:** Enable gossip protocol
- **Default:** `true`
- **Values:** `true`, `false`

#### `max_hops`
- **Description:** Maximum hops for message forwarding
- **Default:** `5`
- **Range:** 1-10
- **Note:** Higher values increase reach but add latency

#### `fanout`
- **Description:** Number of random peers to forward to
- **Default:** `3`
- **Range:** 1-10
- **Note:** Higher values increase reliability but add bandwidth

#### `ttl_seconds`
- **Description:** Message TTL (time-to-live) in seconds
- **Default:** `86400` (24 hours)
- **Note:** Messages expire after TTL to prevent indefinite forwarding

#### `sync_interval`
- **Description:** Anti-entropy sync interval in seconds
- **Default:** `300` (5 minutes)
- **Note:** Periodic reconciliation using vector clocks

#### `cleanup_interval`
- **Description:** Expired message cleanup interval in seconds
- **Default:** `600` (10 minutes)
- **Note:** Remove expired messages from storage

#### `priority`
- **Description:** Default gossip message priority
- **Default:** `normal`
- **Values:** `low`, `normal`, `high`

**Example Configuration:**
```ini
[gossip]
enabled = true
max_hops = 5                 # Max 5 hops
fanout = 3                   # Forward to 3 random peers
ttl_seconds = 86400          # 24-hour TTL
sync_interval = 300          # Sync every 5 minutes
cleanup_interval = 600       # Cleanup every 10 minutes
priority = normal
```

**High-Reliability Configuration:**
```ini
[gossip]
enabled = true
max_hops = 7                 # Increase reach
fanout = 5                   # Increase redundancy
ttl_seconds = 172800         # 48-hour TTL
sync_interval = 180          # Sync every 3 minutes
```

**Low-Bandwidth Configuration:**
```ini
[gossip]
enabled = true
max_hops = 3                 # Reduce hops
fanout = 2                   # Reduce redundancy
ttl_seconds = 43200          # 12-hour TTL
sync_interval = 600          # Sync every 10 minutes
```

---

## Balance / Quota Commands (WebSocket API)

Two read-only commands query a balance-capable provider's `get_balance()`
(`supports_balance()` returns `True` only for DeepSeek and NeuralDeep;
Z.AI, llama.cpp and every other provider answer `unsupported` — Z.AI's
prepaid balance is not read through this path yet).

- **`get_provider_balance(alias=None)`** — one provider: the named `alias`,
  or the agent/default provider when `alias` is omitted. Returns
  `{status: success|unsupported|error, alias, balance}`.
- **`get_provider_balances()`** — every balance-capable provider at once, by
  alias, plus `accounts`: the same balances grouped by wallet. DeepSeek and
  NeuralDeep each bill one wallet across every alias configured against them,
  so two aliases sharing a key are read once, not twice; `accounts` is
  `[{account, provider_type, label, aliases, result}]`, where `account` is a
  provider type, its base_url, and a truncated hash of the key — never the
  key itself. That hash is a sha256 prefix of the API key, meant to let the
  loopback UI tell two keys of the same vendor apart; it is a key
  fingerprint, not an opaque id, and must never be forwarded off the node.
  `balances` (by alias) is kept for backward compatibility; one
  alias's failure is that alias's own error entry, never a failure of the
  whole call.

For NeuralDeep, `balance` also carries a `quota` block — the vendor's
`/v1/limits` normalized into `tier`, `billing_mode`, `can_request`,
`blockers`, `windows` (session/week/per-minute, each `used`/`limit`/
`remaining`/`resets_at`), `parallel_limit` and `blocked_models` — read every
20s at most, floored at 15s between actual vendor requests, backing off on a
403 or other non-2xx and sticky on a 401. See
[decisions/041, amendment 2026-09-28](decisions/041-openai-compatible-gateway-as-a-dpc-surface.md#d5--api-backed-models-are-shareable-and-the-quota-is-a-financial-control)
and the glossary's **quota block** / **vendor account** rows.

---

## Firewall rules (`privacy_rules.json`)

This section moved here from `CLAUDE.md` on 2026-11-15. Access control file format
(`~/.dpc/privacy_rules.json`; a complete example is
[privacy_rules.example.json](../dpc-client/privacy_rules.example.json)):

```json
{
  "hub": {
    "personal.json:profile.name": "allow",
    "personal.json:profile.description": "allow"
  },
  "blocked_nodes": [],
  "node_groups": {
    "friends": ["dpc-node-alice-123", "dpc-node-bob-456"],
    "trusted": ["dpc-node-charlie-789"]
  },
  "groups": {
    "friends": {
      "personal.json:profile.*": "allow",
      "personal.json:knowledge.*": "allow"
    }
  },
  "nodes": {
    "dpc-node-alice-123": {
      "personal.json:*": "allow"
    }
  },
  "compute": {
    "enabled": false,
    "allow_nodes": [],
    "allow_groups": [],
    "allowed_models": []
  },
  "transcription": {
    "enabled": false,
    "allow_nodes": [],
    "allow_groups": [],
    "allowed_models": [],
    "send_to_nodes": [],
    "send_to_groups": []
  },
  "music": {
    "enabled": false,
    "allow_nodes": [],
    "allow_groups": [],
    "steps": [],
    "adapters": [],
    "peer_wait_s": 1800
  },
  "file_transfer": {
    "proved_connection": {
      "file_transfer.allow": "ask",
      "file_transfer.max_size_mb": 1000,
      "file_transfer.allowed_mime_types": ["*"]
    },
    "groups": {
      "friends": {"file_transfer.allow": "allow", "file_transfer.max_size_mb": 100}
    },
    "nodes": {
      "dpc-node-alice-123": {"file_transfer.allow": "allow", "file_transfer.allowed_mime_types": ["image/*"]}
    }
  },
  "notifications": {
    "enabled": true,
    "show_when_focused": false,
    "allowed_events": ["message_received", "file_received", "peer_connected"]
  }
}
```

### A node group's rights over the agents' memory and skills (ADR-049)

Beside its `personal.json:` rules, a node group's rules under `groups.<node group>` hold two
entries for this node's agents. `"memory_layers:L5"`, `"memory_layers:L6"` and
`"memory_layers:EXT"` set to `allow` open that layer, in a chat group holding a member of the
node group, of every agent whose own mark (`agent_profiles.<id>.memory.layer_audience`) is
`shared`. `"skills:shareable": "allow"` opens the skills marked `sharing.shareable: true`
(listed in the prompt and loadable by `execute_skill`); without it such a chat sees no skill.
In a room with several other nodes a layer opens only when every node group of every one of
them allows it; the owner's own node group (`own_node_group`) takes no part, a node in no
node group opens nothing, and the same entries under `nodes.<id>` can only narrow (`deny`).

```json
"node_groups": {"colleagues": ["dpc-node-colleague-1"]},
"groups": {"colleagues": {"memory_layers:L6": "allow", "skills:shareable": "allow"}},
"nodes": {"dpc-node-colleague-1": {"memory_layers:L6": "deny"}}
```

Saving refuses a `groups.<name>` with no node group of that name in `node_groups` (a typo used
to close everything without a word), a `memory_layers:` entry naming no layer and a `skills:`
entry other than `skills:shareable`, under `groups` and under `nodes` alike. The agent itself
writes neither this file nor a chat's `settings.json`, on any turn.

### `blocked_nodes` keeps a node out, and wins over every allow

A node id in it gets no
session either way: the listener closes it after its key is proved and before HELLO_ACK,
telling it nothing (as at `max_proved_connections_per_ip`), and nothing dials it, answers
its Hub offer, relays for it or delivers its gossip. Its group records are kept but not
relayed and wake nobody. In the DHT (UDP) a packet that names a blocked id as its sender
is dropped with no reply and changes nothing, nothing is handed out under that id in
FIND_NODE or FIND_VALUE, and a STORE or a value keyed by it is refused; `block_peer` also
drops its routing entry (replacement cache included) and any value stored under it.
**That check is on the id a packet claims, and nothing proves the claim**: DHT messages
are unsigned, so a block by id stops a client that keeps its id and not one that lies
about it, until the RPCs are signed (a separate card). The list is written by Block
(`block_peer`), which also removes
the node from every group and deletes every other entry in this file that is its id (a key,
a value or a list item; a sandbox path that merely contains the id stays), and is
cleared by Unblock (`unblock_peer`), which restores none of that; the editor's Save keeps
the list on disk and drops any entry that is a blocked id, so a snapshot from before the
Block puts nothing back. A block names a key, so it does not survive the peer's reinstall. Mike's
call, 2026-10-31; the DHT part, Mike's call, 2026-11-05. The group side is in
[GROUP_CHAT.md — Group Management](GROUP_CHAT.md#group-management).

### Transcription has two directions and two permissions

`enabled` / `allow_nodes` /
`allow_groups` / `allowed_models` govern *serving*: whether a peer may use this node's
Whisper. `send_to_nodes` / `send_to_groups` govern the opposite — whether this node's own
audio may leave the machine when local transcription fails and no cloud provider is
configured, which is when the fallback chain asks a peer (Mike's call, 2026-09-07). They
are separate because sharing a model with a friend is not consent to hand them your
microphone. Both send lists default to empty, meaning never; a peer chosen by hand as
`remote:<node>:<alias>` bypasses them, because choosing it is the consent.

### Music: which steps a peer may run on this node's engines (ADR-054)

`music` is off by default. `enabled` and `allow_nodes` / `allow_groups` admit a peer, as for
text inference: the allow-list is the consent, with no card per call (ADR-054 Q2), and a
node in `blocked_nodes` is refused whatever the lists say. `steps` names the steps shared,
from `acestep.generate`, `acestep.cover`, `acestep.repaint`, `yue2.synth`,
`yue2.transcribe`, `yue2.tokenize`, `describe` and `judge`; empty means none, and saving
refuses a name outside that list. `adapters` names the YuE2 adapters shared; empty means
none, so voice adapters (for local listening only) stay unshared until named here. A peer
admitted is told, per step, `shared`, `not_shared` or `unavailable` with the engine's
status word, and the shared adapters it can use, never a path, port or who holds the GPU;
an unshared step reads the same whether its model is installed or not. A peer whose key is
not proved (direct TLS, ADR-041 D2) is refused before any of this is read. Since S2 a peer
can run `yue2.synth` here, one peer's call at a time: only onto a free GPU card (while
anything of the owner or another peer's call holds or waits for it, the call is refused at
once with "the owner's GPU is busy, try again later"). `peer_wait_s` (seconds, default 1800)
bounds the call itself; nothing waits under it. The owner always goes first: a Stop, or the
owner's own job needing the engine, ends a running call, and the peer is told
`cancelled_by_owner` (try again later), not that the engine failed. On the peer's side a
variant refused as busy is tried again three times, 30 s apart, before its job fails.
The output is sent to the peer and deleted here when the peer confirms it or cancels the call.
An output the peer did not take (it left, the send failed, no confirmation came) and a call
that failed are held for `[music] peer_result_hold_h` in `config.ini` (hours, default 24): a
peer that asks again with the same request gets that output or that failure, and the engine
never runs twice for one request. Once the engine runs, a peer that leaves no longer stops
the call; one that leaves while the call still waits for the card drops it. A call cut by a
restart of this node is held as failed `owner_restarted` and not run again; what is past its
hold goes at the next start, or when a request meets it. What is held is the output file and
a record of the call: its request, state, and for an output its passport and media fields.
Lyrics transcription for a peer goes through `transcription`, not here.

### Who may send this node a file

Files, pasted screenshots and voice alike: decided
by the first entry that names the sender, allow or deny, with that entry's size and MIME
limits: its `file_transfer.nodes` entry; else its first group in `node_groups` order that
has a `file_transfer.groups` entry; else, when this node holds a proved connection with it
(`p2p_manager.PROVED_CONNECTION_TYPES`, direct TLS), `file_transfer.proved_connection`,
which an older rules file without the key gets from a code default. **Proved means the
peer proved the key of its own node id, not that anyone knows it**: an inbound direct
connection is accepted from any DPC node that reaches the port, so the default of that
entry is `ask` (allow, 1000 MB, `*` was the first form and was changed after review);
`allow` with its limits is the owner's opt-in, `deny` refuses, and `ask` is a value of
this entry alone. A sender none of these decides for, or whose entry says ask, is not
refused: the offer waits for the user's "allow files from X?", "always allow" writes a
node entry through the editor's save — with the limits of the `proved_connection` entry,
which the dialog prints beside the box — and a decline sends FILE_CANCEL with a
`denial_reason`. For a group file the decision is about the node that sent the offer; its
author is an unsigned field, so the dialog reads "from X via Y" when they differ and the
entry is written for Y. An offer that waits for a person has a deadline: after 120 s with
no answer the receiver refuses it with FILE_CANCEL `no_answer` and drops the download, and
a sender that has had neither FILE_ACCEPT nor FILE_CANCEL for 180 s frees the upload by
itself (`OFFER_ANSWER_DEADLINE_S`, `UNANSWERED_UPLOAD_RELEASE_S` in
`file_transfer_manager.py`, constants and not settings). Mike's call, 2026-10-25.

"Always allow" also takes the sender's other waiting offers of the kinds an allowed sender
sends without a question (a voice message, a screenshot, a group file, a requested file); an
ordinary one-to-one file of another message keeps its own question.

The files of one message are one question, a floating card over any chat: the user takes all
of them, some or none, and the answer covers the files the sender has not offered yet, each
exactly as listed (FILE_OFFER `attachment_list`,
[specs/dptp_v1.md §3.11](../specs/dptp_v1.md#file_offer)). These rules are checked on every
offer first, so a file they refuse is refused whatever was answered.

### Agent tools: `default_enabled` is required (S148)

The canonical default for whether an agent tool is enabled in `privacy_rules.json` lives on `ToolEntry.default_enabled` (single source of truth). When you register a new `ToolEntry` in any `dpc_agent/tools/*.py` module, you **must** pass `default_enabled=True|False` explicitly — there is no derived fallback. `True` = safe-by-default (read-only introspection, sandbox-confined reads, etc.); `False` = opt-in (anything destructive, network-egress, restricted, or that touches user-visible state outside the sandbox). The field defaults to `False` (fail-closed) if omitted, so a forgotten tool will be invisible to agents until the user toggles it on in the UI.

An exception is the owner's to make and is recorded on the `ToolEntry`: `comfyui_cancel_job` is `True` though it changes state outside the sandbox, because it touches only the calling agent's own jobs in its own chat (Mike's call, DPC Project team chat 309, 2026-12-16).

On startup, `firewall.py:_seed_missing_tools_into_rules()` walks the registry and auto-adds any tool absent from `dpc_agent.tools` (global) or each `agent_profiles.<id>.tools` block with the registered `default_enabled`. Existing user values are never overwritten. This eliminates the historical drift where new tools landed in code but stayed invisible until manually added to firewall defaults (AGENT-TOOL-FIREWALL-DEFAULT-DRIFT, closed S148).

### In-app editors

The client provides in-app editors for key configuration files, so files need not be edited
by hand and the service need not restart.

**Personal Context editor:**
- **Location**: the **"📚 View Personal Context"** button in the sidebar
- **Features**: edit mode with live preview; editable Profile fields (name, description);
  editable AI Instructions (primary instructions, bias mitigation settings); real-time
  validation; save without restart; changes apply immediately to active sessions
- **Editable fields**: Profile (name, description, core values); AI Instructions (primary
  instruction text); Bias Mitigation (multi-perspective analysis, challenge status quo,
  cultural sensitivity)
- **Read-only fields**: knowledge topics (managed via the Knowledge Commit system), commit
  history, metadata (version, timestamps)

**Firewall Rules editor:**
- **Location**: the **"🛡️ Firewall Rules"** button in the sidebar
- **Format**: JSON (stored as `~/.dpc/privacy_rules.json`)
- **UI style**: form-based interface matching the Personal Context editor; native HTML form
  elements (no Monaco editor)
- **Features**: tab-based navigation; Edit/Save/Cancel workflow with unsaved changes
  detection; real-time validation on save; hot-reload — changes apply immediately without
  restarting the service
- **Tabs** (as first built; the editor has grown more since, and the screen is the authority):
  - **Hub Sharing**: control what the Hub can see for discovery
  - **Node Groups**: define groups of nodes with add/remove functionality
  - **Inference Sharing**: enable/configure remote inference with checkboxes and textareas
  - **Peer Permissions**: view per-node and per-group access rules
- **Validation**: JSON structure; node ID format (`dpc-node-*`); rule values (`allow`,
  `deny`); compute settings (boolean, lists); node group memberships

**Backend commands** (WebSocket API):
- `get_personal_context` - Load current personal context
- `save_personal_context` - Save updated personal context
- `reload_personal_context` - Reload from disk
- `get_firewall_rules` - Load current firewall rules as JSON dict
- `save_firewall_rules` - Save and validate new firewall rules (accepts JSON dict)

**Hot-reload mechanism:**
- Firewall rules reload automatically when saved via UI
- Personal context updates propagate to active P2P connections
- No service restart required for configuration changes
- WebSocket events notify the UI of successful updates

**Example workflow (Firewall Rules):** open "🛡️ Firewall Rules" → Edit → pick the tab → edit
with the form elements → Save → the backend validates and applies the rules → they take
effect immediately for all new requests; a success message shows and the editor leaves edit
mode after 2 seconds.

**Manual file editing** is still supported: edit the file in an external editor, then use
"Reload from Disk"; the backend validates before applying and rejects invalid changes with
error details.

### UI integration pattern for new firewall fields

When adding a UI component that displays data from `privacy_rules.json` (a node groups
dropdown, a compute settings toggle):
1. The writable store is `firewallRulesUpdated` in `src/lib/services/providers.ts`, re-exported
   from `coreService.ts`; a new UI-reactive field gets its store there the same way
2. `coreService.ts` handles the `firewall_rules_updated` event and sets the store
3. In the UI component, write a load function with a guard flag (like `aiScopesLoaded` in
   `ChatPanel.svelte`) to prevent infinite reactive loops
4. Add a reactive statement that reloads the data when `$firewallRulesUpdated` changes and the
   connection is active
5. The UI then stays in sync with `privacy_rules.json` without a page refresh — for example, the
   AI scopes dropdown reloads immediately after the user saves firewall rules

The pattern is documented in `firewall.py`, `coreService.ts` and `+page.svelte`.

---

## AI providers (`providers.json`)

Configured in `~/.dpc/providers.json`, through the **AI Providers** screen or by hand
(examples in [`dpc-client/providers.example.json`](../dpc-client/providers.example.json)).
Implementations are in `dpc-client/core/dpc_client_core/providers/`; `providers/base.py`
holds `AIProvider`, the base class every provider extends (a conventional base class, not
an `abc.ABC`; [ADR-002](decisions/002-provider-abc.md)). This list moved here from
`CLAUDE.md` on 2026-11-15.

- **Ollama** (`ollama_provider.py`): local models (llama3, mistral, qwen, etc.) via the Ollama
  API; its daemon settings are in [The Ollama daemon's own environment](#the-ollama-daemons-own-environment-not-dpcs-and-dpc-cannot-set-it)
- **llama-server child** (`llamacpp_server`, `llamacpp_server_provider.py`): local GGUF
  models served by a `llama-server` process DPC starts and stops itself, supervised by
  `managers/llama_server_supervisor.py`
  ([ADR-040](decisions/040-local-inference-second-path-as-a-dpc-owned-llama-server.md))
- **Strata** (`strata`, `strata_provider.py`): Flash-Next served by a Strata launcher DPC
  supervises as a second local child (`managers/strata_supervisor.py`), with conversation
  parking; one local engine holds the card at a time. A call served to a peer parks
  (checkpointing on) only when the alias's `guest_conversation_cache` is on and the
  conversation cache has room for it right before the call; otherwise it goes out with
  checkpointing off
  ([ADR-044](decisions/044-strata-as-a-second-supervised-local-engine.md), amendment of
  2026-11-13, which replaced "every peer call is sent with checkpointing off"). When non-empty,
  the alias's `model` field overrides `model_name` in the generated start config and triggers
  a launcher restart on change (`_STRATA_FLAG_KEYS`).
- **OpenAI compatible** (`openai_provider.py`): OpenAI and compatible APIs (OpenAI, LM Studio, etc.)
- **Anthropic** (`anthropic_provider.py`): Claude models
- **DeepSeek** (`deepseek` type, `deepseek_provider.py`): pay-per-token V4 models
  (`deepseek-v4-flash` / `deepseek-v4-pro`) via an OpenAI-compatible endpoint; native
  pay-per-token cost and account-balance tracking, per-call reasoning-effort control
- **NeuralDeep** (`neuraldeep` type, `neuraldeep_provider.py`): OpenAI-compatible gateway
  (qwen3.8/3.6, gpt-oss, gemma-4, kimi) billed in roubles; tools, vision, reasoning, thinking
  off via the `-noreason` model, RUB cost beside the USD meter and wallet balance from
  `/v1/limits`. Cloud, opt-in
- **Z.AI** (`zai` type, `zai_provider.py`): GLM models over the prepaid pay-per-token platform
  API — one provider, one endpoint; the `zai_coding` type is gone (see [Z.AI](#zai) below)
- **Gemini** (`gemini_provider.py`): Google Gemini models
- **GigaChat** (`gigachat_provider.py`): Sber GigaChat models
- **GitHub Models** (`github_models_provider.py`): retired by GitHub on 2026-07-30; the file
  stays one release so an old alias loads and fails each call with that message. Not offered
  in the editor
- **Remote peer** (`remote_peer_provider.py`): offload inference to a connected peer
  ([REMOTE_INFERENCE.md](REMOTE_INFERENCE.md))
- **DPC agent** (`dpc_agent_provider.py`): agent-to-agent inference
- **Whisper** (`whisper_provider.py`): local transcription-only provider

### Z.AI

> ⚠️ **Untested since the rewrite, and the balance is empty.** This section used to
> contradict itself: a warning naming a month-long ban, and eight lines below it, praise
> for the endpoint that caused the ban ("avoids prepaid balance requirements"). Both
> halves are replaced. The code now speaks only to the prepaid platform API, but no live
> call has been made through it — the platform balance read $0.00 on 2026-08-23 and
> `ZAI_API_KEY` is unset — so the paths below are verified against the vendor's docs and
> the test suite, not against a response. Tested providers remain Ollama, Anthropic and
> DeepSeek.

**Which endpoint, and why it is not a preference.** Z.AI sells two things through one
account: the **GLM Coding Plan**, a flat-fee subscription, and the **open platform API**,
prepaid and billed per token. The Coding Plan reaches the models through three base URLs
— `api/anthropic`, `api/coding/paas/v4` and `api/v1` — and the vendor limits it to a
published list of tools:

> "The GLM Coding Plan is limited to use within the following officially supported tools
> and product environments; users may not use their subscription benefits for tools or
> scenarios outside of this scope."
> — [docs.z.ai/devpack/tool/others](https://docs.z.ai/devpack/tool/others), read 2026-08-23

That list holds 19 products (16 coding agents plus OpenClaw, Hermes Agent and
SillyTavern), as read on 2026-08-23. D-PC Messenger is not one of them, and reaching the
Coding Plan from here is what got this account banned for a month. The same account
carries the owner's ZCode subscription, which *is* on the list — so his own use is
legitimate and ours is what puts it at risk. The usage policy counts: "Accounts with more
than three violations may be banned."

`ZaiProvider` therefore **raises at construction** on any of the three subscription URLs
rather than warning, and a 1313 Fair-Usage code — which should be unreachable on the paid
API — is logged at ERROR as a canary rather than retried.

**Implementation.** The `zai` provider type talks to
`https://api.z.ai/api/paas/v4` with the **OpenAI** SDK (`AsyncOpenAI`), converting
Anthropic message and tool shapes on both sides because the agent layer speaks Anthropic.
All four call paths — plain, stream, tools, vision — record usage; the stream sends
`stream_options: {include_usage: true}` and reads the usage-only chunk, which arrives with
an empty `choices`.

**Installation:** nothing extra — `uv sync` in `dpc-client/core`; the openai package is
already included.

**Configuration:**
1. Top up the prepaid balance at [z.ai/manage-apikey/billing](https://z.ai/manage-apikey/billing)
   — auto-recharge is off by default, and the service is suspended when the balance runs out
2. Get an API key from [docs.z.ai](https://docs.z.ai)
3. Set the environment variable:
   ```bash
   export ZAI_API_KEY="your_key_here"
   ```
4. Add to `~/.dpc/providers.json`:
   ```json
   {
     "alias": "zai_glm47",
     "type": "zai",
     "model": "glm-4.7",
     "api_key_env": "ZAI_API_KEY",
     "base_url": "https://api.z.ai/api/paas/v4",
     "context_window": 128000
   }
   ```

**Available models** (as read 2026-08-23):
- **Text:** `glm-5.3`, `glm-5.2`, `glm-5.1`, `glm-5`, `glm-5-turbo`, `glm-4.7`, `glm-4.7-flashx`, `glm-4.7-flash` (free), `glm-4.6`, `glm-4.5`, `glm-4.5-x`, `glm-4.5-air`, `glm-4.5-airx`, `glm-4.5-flash` (free), `glm-4-32b-0414-128k`
- **Vision:** `glm-5v-turbo`, `glm-4.6v`, `glm-4.6v-flashx`, `glm-4.6v-flash` (free), `glm-4.5v`, `glm-ocr`

**Pricing** (USD per 1M tokens, input / cached input / output, from
[docs.z.ai/guides/overview/pricing](https://docs.z.ai/guides/overview/pricing), 2026-08-23):

| Model | Input | Cached | Output |
|---|---|---|---|
| GLM-5.3 / 5.2 / 5.1 | $1.4 | $0.26 | $4.4 |
| GLM-5 | $1.0 | $0.2 | $3.2 |
| GLM-4.7 / 4.6 / 4.5 | $0.6 | $0.11 | $2.2 |
| GLM-4.5-Air | $0.2 | $0.03 | $1.1 |
| GLM-4.7-FlashX | $0.07 | $0.01 | $0.4 |
| GLM-4.7-Flash, GLM-4.5-Flash | free | free | free |

The full table lives in `dpc_agent/pricing.py` (`ZAI_RATES`), which is what the cost meter
reads. DeepSeek's doubled peak hours do **not** apply to these rates — both vendors share
one rate table and `_peak_applies` keeps the windows with the vendor that has them.

**Rate limits:**
Concurrency-based, not token-based — GLM-4.7: 2, GLM-4.6: 3, GLM-4.5: 10 concurrent
requests. Read from the docs during the Coding Plan era and **not re-verified**: the
platform's live limits page (`z.ai/manage-apikey/rate-limits`) is behind a login. The
numbers survive in `dpc_agent/budget.py` and are only reached by an agent explicitly
configured `billing_model = subscription`; a z.ai agent belongs in `pay_per_use`, where
dollars are tracked instead.

---

## See Also

- [Quick Start Guide](../QUICK_START.md) — at the repository root, not in `docs/`
- [WebRTC Setup Guide](./WEBRTC_SETUP_GUIDE.md)
- [GitHub OAuth Setup](./GITHUB_AUTH_SETUP.md)
- [Firewall Configuration](../dpc-client/privacy_rules.example.json)

There is no changelog: the project keeps its history in git and in the backlog instead.

---

**Questions or issues?** [Open an issue](https://github.com/mikhashev/dpc-messenger/issues)
