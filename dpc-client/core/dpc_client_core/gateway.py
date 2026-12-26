"""The gateway: outside tools reach this node's models over loopback, in two forms.

ADR-041. An IDE plugin or a CLI that speaks OpenAI's `/v1/chat/completions`
or Anthropic's `/v1/messages` talks to `127.0.0.1:9997` on the consumer's
own machine (D1) and is let in by a static key in `~/.dpc/.gateway_key`.
What it may ask for is exactly the two serving lists in `privacy_rules.json`
(D5): `compute.serving_local`, whose scarce resource is the card, and
`compute.serving_vendor`, whose scarce resource is money and which is
therefore refused past its per-caller daily ceiling. Every completion is one
call on `LLMManager` and one usage row with `caller_kind="gateway"` on this
node's ledger (D3).

Chat is the whole surface (D1), and what is outside it is said rather than
left to a bare 404: `/v1/embeddings`, `/v1/completions` and Anthropic's legacy
`/v1/complete` — what an IDE client calls when it is indexing a repository or
completing a line rather than talking — are answered `404
endpoint_not_served`, naming the route and the two that are served. An alias
that transcribes and does not chat is left off `/v1/models` for the same
reason: this list is a menu of what can be completed against.

Two switches stand on this door and the table between them is AND (Mike's
call, 2026-09-13): this node's own aliases are served only while
`compute.enabled` in `privacy_rules.json` and `[gateway] enabled` in
`config.ini` are both true. `compute.enabled` governs what this node gives —
off, it shuts the peer door as it always has and its own aliases here as well
— while `[gateway] enabled` shuts this door alone, which is what the owner's
own tools need. Neither governs what this node asks for: a `remote:` name is
the peer's door (Mike's call, 2026-09-14), so a node that shares nothing
still calls its peers through its own gateway.

Two layers, on purpose. `Gateway` is the internal one — alias, serving
class, quota or card, one call, one row — and knows nothing about HTTP.
`GatewayServer` is the HTTP surface over it — the listener, the key, the
Host check, parsing and rendering — in two wire shapes: the OpenAI one and,
over the same `Gateway`, listener, key, lists, quota and row writer, the
Anthropic Messages one (D4 amendment). Both shapes hand the turns to
`LLMManager.query_messages` un-flattened, in the Anthropic shape — the one
shape the provider layer takes together with tools: a `tools` list travels
to a provider that calls tools natively and a returned call comes back as a
`tool_use` block or a `tool_calls` entry, so the client's own loop — Claude
Code's, Continue's — runs against the model behind this node. The OpenAI
form converts at this edge and nowhere else: `arguments` is a JSON string
on its wire and an object inside. Both routes are handed the turns and the
tools alike: the peer wire carries `messages`, `system` and `tools` beside
the prompt (DPTP v1.7), and a stream is written as the chunks arrive —
REMOTE_INFERENCE_CHUNK frames from the host, the door's own chunks locally.
A peer whose menu row says it has no tool path is refused here by name
before the round trip, and refused again by the host on the wire; neither
answers a request with tools by quietly dropping them. What a tool field
asks and no provider here can do (`tool_choice` forcing, one call at a
time) is refused by name rather than dropped: every degradation is said on
the wire.

Two more things the peer wire under this door already carries now cross it
(D4 amendment, 2026-09-14). **Reasoning effort**: OpenAI's `reasoning_effort`
and the Messages form's `output_config.effort` and `thinking: {type:
disabled}` travel to the provider on the local route and to the host on the
peer route, where the host caps it and names what it served. The vocabulary is
the alias's own: the alias is resolved first, and the word is then checked once
against that alias's words — `reasoning_words` on the peer's menu row,
`declared_reasoning_words` on this node's — as written and never folded onto
the shared scale first, which is what made `xhigh` unreachable on the very
model that named it (live, 2026-09-14). The shared scale `off, low, medium,
high, max` stands in only for an alias whose model named no words, and folds
`xhigh` to `high` there alone. A word that reaches no rung is a 400 listing
that alias's words — one door, one dictionary — and the row then names the rung
the call ran on rather than the word that asked for it. `thinking` enabled or
adaptive without an effort word asks for the alias's effective default — the
rung its menu row advertises (`effective_reasoning_default`) — which is not a
degradation and is said nowhere. **Images**: a `data:` URL in an
OpenAI `image_url` part, or an Anthropic `image` block whose source is
base64, stays an `image` block in its own user turn and is also copied as the
two fields DPTP §3.4 requires onto a flat list beside the prompt. On the local
route a request with tools hands the turns, images in place, to the tools
path — a screenshot in a Claude Code session, which always attaches tools,
and every later turn whose history still holds it — and a request without
tools takes the vision entry point with the flat list. The peer route does the
same across the hop: beside tools the turns travel with their image blocks and
no flat list, to a host whose menu row says `serves_images_with_tools`; without
tools the flat list travels beside turns stripped of their images, so an
image's position among the turns is not preserved there. What this node will
not do it refuses by name: fetching an `http(s)` URL, an image past
`[vision] max_image_size_mb` (413, the same cap the P2P door enforces), images
beside tools on a local alias whose provider has no tool path or cannot see,
and on a peer alias whose menu row does not say `serves_images_with_tools` —
absent included, because an older host may drop the pictures — an alias or a
peer that says it has no vision, and a peer alias whose menu row lists the
effort words its model knows and not the one that was asked for.

A third kind of name, `remote:<node_id>:<alias>`, is a connected peer's
alias as that peer serves it to this node (D4 step 4): `/v1/models` lists
one row per alias on each proved peer's menu, owned by the peer, and a
completion on such a name is one `request_inference_from_peer` over a
connection whose key was proved (D2 — direct TLS only; WebRTC, relay and
gossip prove no sender, and a peer on one of them is refused by name, never
fallen back from). The card and the vendor key are the host's, so the peer
route takes no local lock and reads no local quota; the row it leaves is the
requester's half of a double entry (D3): the wire's `request_id`, the host's
counts, the host's billing model and cost copied or left absent — this node
did not run the call and does not price it. The host attributes the call to
the proved sender, which is this node; nothing here declares anyone else (D7).
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import os
import secrets
import shlex
import stat
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Sequence, Tuple

from aiohttp import web
from dpc_protocol.protocol import PeerRefused

from .action_ledger import ActionLedger, default_action_ledger, format_action_line
from .dpc_agent.llm_adapter import DpcLlmAdapter
from .dpc_agent.pricing import get_billing_model, price_call, vendor_ceiling_currency
from .firewall import TRANSCRIPTION_ONLY_PROVIDER_TYPES, ServingLists
from .guest_vendor_quota import guest_vendor_quota_refusal
from .llm_manager import accepts_reasoning_effort, entry_point_for, flatten_messages
from .managers.llama_server_supervisor import (
    ENGINE_STATES,
    CardQueueRefusal,
    InsufficientHostResourcesError,
    LlamaServerSupervisor,
    card_held_for,
    engine_state,
    card_queue_refusal_in,
    in_the_slot_queue,
    insufficient_host_resources_in,
    note_caller_call,
    runs_on_a_local_engine,
    swap_policy,
)
from .node_ledger import (
    ENGINE_FIELDS,
    TARIFF_FIELDS,
    NodeLedger,
    default_ledger,
    response_counts,
    stated_output_includes_thinking,
    stated_thinking_source,
    usage_row,
)
from .p2p_manager import PROVED_CONNECTION_TYPES
from .providers.base import (
    REASONING_EFFORTS,
    REASONING_OFF,
    declared_reasoning_words,
    effective_reasoning_default,
    image_blocks_in_turns,
    normalize_reasoning_effort,
    reasoning_word_for,
)
from .utils.image_utils import exceeds_byte_cap

if TYPE_CHECKING:
    from .service import CoreService

logger = logging.getLogger(__name__)

# The listener's only address (ADR-041 D1). `[gateway] host` is read so a
# different value can be refused by name, never so it can be honoured.
GATEWAY_HOST = "127.0.0.1"
# Static, generated once, never regenerated on restart: Continue and its kind
# keep the key in their config. Rotation is `rotate_gateway_key`.
GATEWAY_KEY_NAME = ".gateway_key"
CALLER_KIND = "gateway"
# The two names a loopback client may put in Host; anything else is not us.
HOST_NAMES = ("127.0.0.1", "localhost")

_ERROR_TYPES = {
    400: "invalid_request_error",
    401: "authentication_error",
    403: "permission_error",
    404: "invalid_request_error",
    413: "invalid_request_error",
    429: "insufficient_quota",
    502: "server_error",
    503: "server_error",
    504: "server_error",
}
# The same statuses in the Anthropic vocabulary: the message text is shared,
# only the envelope and the type word differ between the two shapes.
_ANTHROPIC_ERROR_TYPES = {
    400: "invalid_request_error",
    401: "authentication_error",
    403: "permission_error",
    404: "not_found_error",
    413: "request_too_large",
    429: "rate_limit_error",
    502: "api_error",
    503: "api_error",
    504: "api_error",
}
def write_gateway_key(key_path: Path, key: str) -> None:
    """Write the key so nothing can read a half-written one: temp file, mode
    set before it has the real name, then an atomic `os.replace`. The mode
    call is advisory on Windows, as it is for `.ws_token`."""
    key_path = Path(key_path)
    key_path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp_name = tempfile.mkstemp(dir=str(key_path.parent), prefix=".gateway_key.")
    temp_path = Path(temp_name)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(key)
        try:
            os.chmod(temp_path, stat.S_IRUSR | stat.S_IWUSR)  # 0o600
        except OSError as chmod_err:
            logger.debug("chmod 0o600 on %s skipped: %s", key_path, chmod_err)
        os.replace(temp_path, key_path)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise


def new_gateway_key() -> str:
    """The one generator: first start and rotation mint the same kind of secret."""
    return secrets.token_urlsafe(32)


def rotate_gateway_key(key_path: Path) -> str:
    """Write a new key over `key_path` and return it. A listener holding the
    old key in memory is the caller's to update — `GatewayServer.rotate_key`
    does both."""
    key = new_gateway_key()
    write_gateway_key(key_path, key)
    logger.info(
        "Gateway key rotated at %s; a client still configured with the old key is answered 401",
        key_path,
    )
    return key


def mask_gateway_key(key: Optional[str]) -> Optional[str]:
    """`wtHZ…opY4`: the key's own first four characters and its own last
    four, enough to tell two keys apart and to recognise the one in the file,
    never enough to use one.

    No prefix is invented. This door's key is `secrets.token_urlsafe(32)` and
    begins with no vendor marking, so the older `sk-…abcd` made the mask and
    the clear key on one screen read as two different keys
    (THE-MASKED-GATEWAY-KEY-INVENTS-AN-SK-PREFIX-THE-REAL-KEY-DOES-NOT-HAVE).

    A key of eight characters or fewer is `…` alone: its first four and its
    last four would be the whole of it. None where there is no key, so a card
    can say which of the two it is.
    """
    if not key:
        return None
    if len(key) <= 8:
        return "\u2026"
    return f"{key[:4]}\u2026{key[-4:]}"


@dataclass(frozen=True)
class MenuEntry:
    """One row of the chat menu, in the form both readers of it need.

    `/v1/models` and the paste-ready client blocks are one list seen twice,
    built by `Gateway.chat_menu`. `id` is what goes in a client's model field
    — a bare alias for this node's own, `remote:<node_id>:<alias>` for a
    peer's; `label` is the short string a dropdown shows, never the id, which
    for a peer's row is some sixty characters. `row` is the peer's own
    `PROVIDERS_RESPONSE` row, kept so `/v1/models` can carry the host's
    `tariff`, `settings` and `context_window` off the same pass; `as_dict` is
    what leaves the backend and it stays behind.

    `context_window` is what one conversation may occupy, resolved by the half
    that owns the number — `stated_context_window` off a peer's row,
    `Gateway.local_context_window` for this node's own — and None where
    nobody knows.
    """

    id: str
    owner: str  # "local" | "vendor" | "peer"
    alias: str
    label: str
    peer_id: Optional[str] = None
    peer_name: Optional[str] = None
    row: Optional[Dict[str, Any]] = None
    context_window: Optional[int] = None

    def as_dict(self) -> Dict[str, Any]:
        """The row that leaves the backend.

        `context_window` is **present and null** where the window is unknown,
        deliberately unlike the `/v1/models` row, which omits the key: the UI
        reading this list has to tell «nobody knows the window» from «this
        backend is too old to send it».
        """
        return {
            "id": self.id,
            "owner": self.owner,
            "alias": self.alias,
            "label": self.label,
            "peer_id": self.peer_id,
            "peer_name": self.peer_name,
            "context_window": self.context_window,
        }


def stated_context_window(row: Dict[str, Any]) -> Optional[int]:
    """The `context_window` a row states, or None where it states nothing.

    Read, never recomputed: on a peer's `PROVIDERS_RESPONSE` row the number is
    the host's own statement about its own alias (DPTP §3.5); on a menu row it
    is what `chat_menu` already resolved. A host that does not know states
    None, as does one too old to carry the key; `True` is not a window, which
    is why `bool` is excluded by name.
    """
    window = row.get("context_window")
    if isinstance(window, int) and not isinstance(window, bool):
        return window
    return None


# What the blocks name where the menu is empty: a configuration to fix rather
# than a blank card.
EMPTY_MENU_ID = "<alias>"

# Where the settings block suggests its file goes, and what starts the client
# with it. One name for both, so the note cannot send the reader to a file the
# launch line does not read.
CLAUDE_CODE_SETTINGS_FILE = "~/.claude/dpc-settings.json"

# The three values the settings block carries beside the door's own address,
# key and model. Variable names and values are the owner's working
# configuration (Mike, 2026-09-21), not read off that client's documentation:
# a local model answers slowly, so the client's own timeout has to outlast it
# (3000000 ms = 50 minutes); a door on loopback wants no telemetry or update
# traffic going out beside it; and the token reminder counts against a window
# this door states itself under CLAUDE_CODE_MAX_CONTEXT_TOKENS, so it would be
# a second, worse answer to a question already answered.
CLAUDE_CODE_FIXED_ENV = {
    "API_TIMEOUT_MS": "3000000",
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    "CLAUDE_CODE_TOTAL_TOKENS_REMINDER": "off",
}


def default_menu_id(entries: Sequence[Dict[str, Any]]) -> Optional[str]:
    """Which entry a client is configured for when nobody has chosen: this
    node's first local row, else the menu's first row, else none. Local first
    because it is the one this machine answers with no peer connected."""
    local = next((entry for entry in entries if entry.get("owner") == "local"), None)
    chosen = local or (entries[0] if entries else None)
    return chosen.get("id") if chosen else None


def resolve_menu_id(entries: Sequence[Dict[str, Any]],
                    selected_id: Optional[str] = None) -> Optional[str]:
    """The id the single-model blocks are rendered for: the owner's choice
    while the menu still carries it, the default otherwise. One function for
    both the id `get_gateway_client_lines` echoes and the id inside the
    blocks, so the two cannot be two ids."""
    if selected_id and any(entry.get("id") == selected_id for entry in entries):
        return selected_id
    return default_menu_id(entries)


def _menu_choice_note(entries: Sequence[Dict[str, Any]], chosen: Dict[str, Any]) -> str:
    """What a single-model block says about the model it names: which entry of
    the menu it is, and how many others `/v1/models` carries beside it."""
    if chosen.get("id") == EMPTY_MENU_ID:
        return "the alias name, as in /v1/models, which is empty on this node right now"
    if len(entries) == 1:
        return "the one model /v1/models lists"
    label = chosen.get("label") or chosen.get("id")
    return (f"{label}, one of the {len(entries)} models /v1/models lists"
            " — any other id on that list goes here too")


def client_config_lines(
    port: int,
    key: str,
    entries: Sequence[Dict[str, Any]],
    selected_id: Optional[str] = None,
) -> List[Dict[str, str]]:
    """The paste-ready configuration for the clients this door is for.

    `docs/CONFIGURATION.md` carries this function's output verbatim for the
    two clients it documents, and a test compares them, so the page and the
    button cannot drift. The key is in clear because these lines are pasted
    into another tool's config; `get_gateway_state` is the masked answer.

    `entries` are `MenuEntry.as_dict()` rows — the menu `/v1/models` renders,
    a proved peer's models included, and not this node's serving lists, which
    are narrower. Continue gets one array element per entry, titled by the
    short label. Cursor and Claude Code name one entry, and say which of the
    menu it is.

    Every value in the shell block goes through `shlex.quote`, because an
    alias may carry a space: this node's own is `qwen3.8 27b Mythos`, and
    bare, `export ANTHROPIC_MODEL=qwen3.8 27b Mythos` sets the variable to
    the first word and answers `export: '27b': not a valid identifier`
    (measured 2026-09-14). A value that needs no quoting keeps none, so an
    ordinary alias renders the line that was there before. The Continue
    block is JSON and the Cursor block is prose, each quoted by its own
    syntax; the curl line names no alias and holds its key inside double
    quotes already.

    Claude Code gets two blocks, because the owner launches it from a file:
    the `export` lines, and the settings JSON `claude --settings <file>`
    reads, which is also the only one of the two a Windows or PowerShell
    prompt can use at all. The JSON has nowhere to put a comment, so the
    menu note and the launch line ride in that row's `note`, beside the body
    the Copy button hands over rather than inside it — `note` is on that row
    alone, and a client that has none renders as it always did.

    The Claude Code blocks state `CLAUDE_CODE_MAX_CONTEXT_TOKENS` when the
    chosen entry states a window, and no such line at all when it does not:
    that binary, given a model name it does not know, announces it keeps the
    session within 200k — a guess, and below this node's own 215040 — so a
    number we do not have must not be invented here either.

    Publishing the window is what makes a client fill to it, and the guard
    that would catch the consequence cannot see it: `window_outgrows_pool`
    (`llama_server_supervisor.py`) tests one conversation against the whole
    pool, `window > n_ctx`, while `n_ctx` is one pool every slot shares
    (`kv_unified`) and `n_parallel` slots may each fill to the published
    window. `n_parallel × window` against `n_ctx` is the comparison that would
    catch it, and no `window > n_ctx` test can by construction. The owner
    decided to publish anyway, informed; this is the cost it was weighed
    against, and neither a runtime warning nor a smaller `n_parallel` was part
    of that decision.
    """
    base = f"http://{GATEWAY_HOST}:{port}"
    rows = [entry for entry in entries if entry.get("id")] or [
        {"id": EMPTY_MENU_ID, "owner": "local", "alias": EMPTY_MENU_ID, "label": EMPTY_MENU_ID}
    ]
    chosen_id = resolve_menu_id(rows, selected_id) or EMPTY_MENU_ID
    chosen = next(entry for entry in rows if entry.get("id") == chosen_id)
    note = _menu_choice_note(rows, chosen)
    claude_code = [
        f"export ANTHROPIC_BASE_URL={shlex.quote(base)}",
        f"export ANTHROPIC_API_KEY={shlex.quote(key)}",
        f"export ANTHROPIC_MODEL={shlex.quote(chosen_id)}        # {note}",
    ]
    window = stated_context_window(chosen)
    if window is not None:
        claude_code.append(
            f"export CLAUDE_CODE_MAX_CONTEXT_TOKENS={shlex.quote(str(window))}"
        )
    # The same door, the same key and the same model, as the file that client
    # is launched with: `export` is POSIX shell only, so the block above is
    # unpastable on Windows `cmd` and PowerShell, while a settings file is read
    # the same on all three. Nothing here is quoted for a shell — JSON quotes
    # its own values, and `shlex.quote` would write apostrophes into an alias
    # that carries a space. The window is the one `window` above already read.
    settings_env = {
        "ANTHROPIC_AUTH_TOKEN": key,
        "ANTHROPIC_BASE_URL": base,
        "API_TIMEOUT_MS": CLAUDE_CODE_FIXED_ENV["API_TIMEOUT_MS"],
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC":
            CLAUDE_CODE_FIXED_ENV["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"],
        # One model on all three tiers: that client sends its background and
        # subagent calls to the small and the large tier, and a tier left
        # unpinned names a model this door does not serve.
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": chosen_id,
        "ANTHROPIC_DEFAULT_SONNET_MODEL": chosen_id,
        "ANTHROPIC_DEFAULT_OPUS_MODEL": chosen_id,
        "CLAUDE_CODE_TOTAL_TOKENS_REMINDER":
            CLAUDE_CODE_FIXED_ENV["CLAUDE_CODE_TOTAL_TOKENS_REMINDER"],
    }
    if window is not None:
        settings_env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] = str(window)
    settings_note = (
        f"The model on all three tier pins is {note}."
        f" JSON carries no comment, so this line stands outside the block:"
        f" save the body as {CLAUDE_CODE_SETTINGS_FILE} and start the client"
        f" with `claude --settings {CLAUDE_CODE_SETTINGS_FILE}`."
    )
    blocks = [
        f'    "title": "DPC {entry.get("label") or entry["id"]}",\n'
        f'    "provider": "openai",\n'
        f'    "apiBase": "{base}/v1",\n'
        f'    "apiKey": "{key}",\n'
        f'    "model": "{entry["id"]}"'
        for entry in rows
    ]
    continue_text = '{\n  "models": [{\n' + "\n  }, {\n".join(blocks) + "\n  }]\n}"
    return [
        {"client": "continue", "text": continue_text},
        {"client": "cursor", "text": (
            "Settings > Models > OpenAI API Key > Override base URL\n"
            f"Base URL: {base}/v1\n"
            f"API key: {key}\n"
            f"Model: {chosen_id}\n"
            f"       # {note}"
        )},
        {"client": "claude_code", "text": "\n".join(claude_code)},
        {"client": "claude_code_settings",
         "text": json.dumps({"env": settings_env}, indent=2),
         "note": settings_note},
        {"client": "curl", "text": (
            f'curl {base}/v1/models -H "Authorization: Bearer {key}"'
        )},
    ]


# A model name under this prefix is a peer's alias, `remote:<node_id>:<alias>`
# — the form this node already gives a peer's provider for transcription and
# in `remote_peer` configs, so one name means one thing everywhere.
REMOTE_PREFIX = "remote:"
# Requests under this prefix are answered in the Anthropic envelope, the rest
# in the OpenAI one; the guard chooses by path because it answers before any
# handler runs.
MESSAGES_PATH = "/v1/messages"
# The Anthropic legacy Text Completions path. Named beside the Messages one
# because the envelope a refusal wears is chosen by path before any handler
# runs, and a client speaking that dialect must read an Anthropic error even
# when what it asked for is not served at all.
COMPLETE_PATH = "/v1/complete"
ANTHROPIC_PATHS = (MESSAGES_PATH, COMPLETE_PATH)

# What an IDE client calls when it is not chatting — indexing a repository,
# completing a line — and what this door answers to each: a 404 naming the
# route and pointing at the two it does serve, rather than aiohttp's bare one
# with no body (ADR-041 D1, amendment 2026-09-14). `endpoint_not_served` is
# this door's own HTTP code word, in the family of `model_not_found` and
# `card_busy`; no DPTP command learns it, because nothing crosses the wire.
UNSERVED_ROUTES = {
    "/v1/embeddings": (
        "/v1/embeddings is not served: this gateway serves chat — POST /v1/chat/completions "
        "(the OpenAI form) and POST /v1/messages (the Anthropic one), with GET /v1/models for "
        "the menu. The one embedding model on this node belongs to an agent's own memory index: "
        "it is no provider alias, it stands in neither compute.serving_local nor "
        "compute.serving_vendor, and what is shared is not shared onward (ADR-041 D1, D7)"
    ),
    "/v1/completions": (
        "/v1/completions is not served: the legacy completions form has no route here. Send the "
        "same prompt as one user turn to POST /v1/chat/completions, which this gateway serves; "
        "GET /v1/models lists the aliases it answers for"
    ),
    "/v1/responses": (
        "/v1/responses is not served: the OpenAI Responses API has no route here. A client that defaults "
        "to it (Codex, for one) has to be set to Chat Completions and send to POST "
        "/v1/chat/completions, which this gateway serves; GET /v1/models lists the aliases it answers for"
    ),
    COMPLETE_PATH: (
        "/v1/complete is not served: the legacy Anthropic Text Completions form has no route "
        "here. Send the same prompt as one user message to POST /v1/messages, which this gateway "
        "serves; GET /v1/models lists the aliases it answers for"
    ),
}


class GatewayError(Exception):
    """A request refused or failed; `status` is what the shape layer answers with."""

    def __init__(self, status: int, message: str, code: str = "", retry_after_sec: Optional[float] = None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code
        # Seconds until the refusal clears — a vendor window reset or UTC
        # midnight (ADR-041 D5, amendment 2026-09-29). Set only where known;
        # `_guard` turns it into a `Retry-After` header.
        self.retry_after_sec = retry_after_sec


class GatewayConfigError(ValueError):
    """A configuration error: the gateway stays shut rather than guess."""


@dataclass(frozen=True)
class Completion:
    """One answered call, in the terms both HTTP shapes render from.

    `alias` is the name the client asked for and both shapes echo — on the
    peer route the `remote:` form, while the row carries the alias as the
    peer names it. `cost_amount` is always None on the peer route: this node
    did not run the call and does not price it, and the host's own cost is not
    on the wire (D3, amendment). `cost_currency` is its unit, None with it.
    A picture resized or converted on its way to the model (`image_notes` of
    `LLMManager.query`) is not reported here: neither wire shape has a field
    for it and the wire formats are not changed, so the note stays in the log.
    """
    request_id: str
    alias: str
    owner: str  # "local" | "vendor" | the peer's node id
    route: str  # "local" | "peer"
    model: Optional[str]
    text: str
    prompt_tokens: Optional[int]
    completion_tokens: Optional[int]
    thinking_tokens: Optional[int]
    started_at: datetime
    duration_s: float
    billing: str
    cost_amount: Optional[float]
    cost_currency: Optional[str] = None
    # What the provider said it stopped on, in its own OpenAI vocabulary, or
    # None when it said nothing; each shape converts on its way to the wire.
    finish_reason: Optional[str] = None
    # Whether `completion_tokens` already holds `thinking_tokens`, as the node that counted said.
    output_includes_thinking: str = "unknown"
    # The calls the model made, as the Anthropic `tool_use` blocks the door
    # returns them in; the OpenAI form converts on its way out.
    tool_calls: List[Dict[str, Any]] = field(default_factory=list)
    # The reasoning text `thinking_tokens` counts, or None where there is none.
    thinking: Optional[str] = None
    # How much of `prompt_tokens` the engine or vendor served from its cache, the
    # ledger row's `cached_tokens`; None where nobody measured it (the peer wire
    # carries none), and then the shapes print no field rather than a zero.
    cached_tokens: Optional[int] = None
    # The sentence that tells the client a call was cut at the output limit, already at the end
    # of `text`. A stream that wrote the text before it knew writes this alone, after a blank line.
    cut_note: str = ""


def _finish_reason(reported: Optional[str], tool_calls: List[Dict[str, Any]]) -> Optional[str]:
    """The provider's own word, except that a turn which returned a call
    stopped on it: DeepSeek's tools path reports no stop word at all, and a
    client handed a `tool_use` block under `end_turn` would not run the tool."""
    if tool_calls and reported in (None, "stop"):
        return "tool_calls"
    return reported


# A provider's word for a reply that reached its output limit, as `dpc_agent/loop.py` reads it.
_OUTPUT_LIMIT_WORDS = frozenset({"length", "max_tokens"})
# What a call the output ended inside had written is kept for the person to open; this many files stay.
UNEXECUTED_KEPT = 20


def _unexecuted_dir() -> Path:
    """Beside the ledger, under the same home rule (`node_ledger.ledger_dir`)."""
    from dpc_protocol.paths import dpc_home
    return dpc_home() / "gateway" / "unexecuted"


def _keep_unexecuted(request_id: str, written: List[Tuple[str, str]]) -> Optional[str]:
    """What cut calls had written, in one file named for the request; its address, or None when
    it could not be kept: the note then has no address and the turn still ends the same way."""
    stem = "".join(c if c.isalnum() or c in "-_" else "_" for c in str(request_id or "")) or uuid.uuid4().hex
    body = "\n\n".join(f"--- tool call `{name or 'unnamed'}` ---\n{arguments}" for name, arguments in written)
    folder = _unexecuted_dir()
    path = folder / f"{stem}.txt"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(dir=folder, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
                handle.write(body)
            os.replace(temp_name, path)
        except BaseException:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise
    except OSError as e:
        logger.warning("Gateway request %s: what its cut call had written was not kept: %s", request_id, e)
        return None
    try:
        older = sorted((p for p in folder.glob("*.txt") if p != path),
                       key=lambda p: (p.stat().st_mtime_ns, p.name), reverse=True)
        for stale in older[UNEXECUTED_KEPT - 1:]:
            stale.unlink()
    except OSError as e:
        logger.warning("Gateway: the folder of unexecuted calls was not trimmed: %s", e)
    return str(path.resolve())


def _without_the_cut_call(
    request_id: str, finish_reason: Any, text: str, tool_calls: List[Dict[str, Any]],
    unreadable: Dict[int, str], ceiling: Any,
) -> Tuple[str, List[Dict[str, Any]], str]:
    """`(text, calls, note)` for a reply the output limit ended. A call whose arguments did not
    parse, and a last call with none (`{}` is what a closed object and a cut one both say), never
    reach the client: it would run them on nothing. A call finished before the next began stays.
    The note says what happened, once, for the client to show; nothing else about the reply changes.
    The model of this is `loop._take_out_cut_calls` and `_cut_call_request`."""
    if not (isinstance(finish_reason, str) and finish_reason.lower() in _OUTPUT_LIMIT_WORDS):
        return text, tool_calls, ""
    whole: List[Dict[str, Any]] = []
    cut: List[Tuple[int, Dict[str, Any]]] = []
    for position, call in enumerate(tool_calls):
        if position in unreadable or (position == len(tool_calls) - 1 and not call.get("input")):
            cut.append((position, call))
        else:
            whole.append(call)
    if not cut:
        return text, tool_calls, ""
    written = [(call.get("name") or "", unreadable[position]) for position, call in cut
               if unreadable.get(position)]
    kept_at = _keep_unexecuted(request_id, written) if written else None
    called = ", ".join(f"`{n}`" for n in dict.fromkeys(call.get("name") or "unnamed" for _, call in cut))
    stopped_at = (f"the output limit of {ceiling} tokens"
                  if isinstance(ceiling, int) and not isinstance(ceiling, bool) and ceiling > 0
                  else "the output limit")
    note = f"Your call of {called} was cut at {stopped_at}, inside its arguments, so it was not executed."
    if kept_at:
        note += f" What it had written is kept at `{kept_at}`."
    note += " Make the call again with less in it, in smaller parts if it is long."
    return (f"{text}\n\n{note}" if text else note), whole, note


def _reasoning_text(value: Any, answer: Any) -> Optional[str]:
    """Reasoning as the door hands it over: non-empty text or nothing, because on
    the peer route the wire can carry anything and a client's parser is next; and
    nothing where it is the answer, which a provider that got no answer returns."""
    if not isinstance(value, str) or not value:
        return None
    return None if isinstance(answer, str) and value.strip() == answer.strip() else value


def _wire_finish_reason(value: Any) -> Optional[str]:
    """The host's `finish_reason` for this node's row: a string or None, since
    `usage_row` refuses anything else and the wire can carry anything."""
    return value if isinstance(value, str) else None


def parse_remote_name(name: str) -> Optional[Tuple[str, str]]:
    """`(node_id, alias)` for a `remote:<node_id>:<alias>` name, None for any
    other name, and a 404 for a name that starts the form and does not finish
    it — a half-written peer name must not fall through to the local lookup.
    """
    if not name.startswith(REMOTE_PREFIX):
        return None
    parts = name.split(":", 2)
    if len(parts) != 3 or not parts[1] or not parts[2]:
        raise GatewayError(
            404,
            f"model '{name}' is not a peer alias: the form is remote:<node_id>:<alias>",
            "model_not_found",
        )
    return parts[1], parts[2]


# A provider type that transcribes and does not chat. `local_whisper` is the
# one this node ships (`llm_manager.PROVIDER_REGISTRY`), and its provider
# answers `generate_response` with `NotImplementedError`; `firewall.py` counts
# it among `LOCAL_PROVIDER_TYPES`, so such an alias may legitimately stand in
# `compute.serving_local` and be offered to a peer for transcription — it is
# simply not a chat model, on either half of this door's menu.
# The set itself, TRANSCRIPTION_ONLY_PROVIDER_TYPES, lives in firewall.py.


def serves_chat(provider_type: Optional[str]) -> bool:
    """Whether an alias of this provider type can answer a chat completion.

    The type is the only statement either half of the menu makes about what an
    alias does — this node's registry for its own aliases, the peer's own
    `type` field on a `PROVIDERS_RESPONSE` row (`service.build_p2p_provider_info`).
    A type this node has no name for is read as chat rather than hidden: a host
    newer than this node may serve a chat provider we cannot name, and a false
    absence is invisible to the caller while a false presence is now a refusal
    it can read.
    """
    return provider_type not in TRANSCRIPTION_ONLY_PROVIDER_TYPES


def refuse_a_transcription_alias(
    name: str, provider_type: Optional[str], *, served_by: str = "",
) -> None:
    """A transcription-only alias is refused here, by name, before any call.

    Refused with `model_not_found` — the word this door already uses for «not
    on the chat menu», and the same word `/v1/models` now makes true by leaving
    such an alias off it. No new wire word is coined for the case; the reason
    is in the message (ADR-041 D1, amendment 2026-09-14).
    """
    if serves_chat(provider_type):
        return
    says = (f"peer {served_by}'s menu row says its type is '{provider_type}'" if served_by
            else f"this node's registry gives it type '{provider_type}'")
    raise GatewayError(
        404,
        f"model '{name}' transcribes and does not chat: {says}, a provider with no text "
        "generation path, and this door serves chat only. GET /v1/models lists the aliases "
        "that answer a completion and no longer offers this one",
        "model_not_found",
    )


class Gateway:
    """The internal layer: one alias, one call, one row. No HTTP in here."""

    def __init__(
        self,
        core_service: "CoreService",
        *,
        ledger: Optional[NodeLedger] = None,
        inference_lock: Optional[asyncio.Semaphore] = None,
    ):
        self._core = core_service
        self._ledger = ledger
        # The card admits one generation at a time, and the peer door already
        # holds that rule in `P2PCoordinator._peer_inference_lock`; the service
        # hands the same semaphore here so a gateway call and a peer call queue
        # on one line instead of paging the model out between them. A private
        # Semaphore(1) stands in when no coordinator exists.
        self._inference_lock = inference_lock or asyncio.Semaphore(1)

    @property
    def caller(self) -> str:
        """Whose call this is: on loopback the client is the local user, so
        the row carries this node's own id (ADR-041 D7 keys attribution to
        the proved sender, and here that is us)."""
        return self._core.p2p_manager.node_id

    def provider_types(self) -> Dict[str, Optional[str]]:
        providers = getattr(self._core.llm_manager, "providers", None) or {}
        return {
            alias: (getattr(provider, "config", None) or {}).get("type")
            for alias, provider in providers.items()
        }

    def compute_sharing_on(self) -> bool:
        """Whether `compute.enabled` is true right now (Mike's call, 2026-09-14).

        The flag governs what this node *gives*: its peer door, where
        `can_request_inference` reads it, and its own aliases here. Two
        switches stand on those and the table is AND — served only while
        `compute.enabled` and `[gateway] enabled` are both true. It governs
        nothing this node *asks* for: a `remote:<node_id>:<alias>` name is the
        peer's door, guarded by that peer's own flag. Asked of the live
        firewall every request: a door holding a copy would keep serving after
        the owner turned sharing off.
        """
        return bool(getattr(self._core.firewall, "compute_enabled", False))

    def refuse_unless_compute_sharing(self, alias: str) -> None:
        """The one place the shut door is said, for this node's own aliases."""
        if self.compute_sharing_on():
            return
        raise GatewayError(
            404,
            f"model '{alias}' is not served: compute.enabled is false in privacy_rules.json, which "
            "closes this node's own aliases on both of its doors — the peer door and this loopback "
            "gateway, which serves them only while compute.enabled and [gateway] enabled are both "
            "true. A peer's model is reachable from here whatever this flag says: call it by its "
            "remote:<node_id>:<alias> name, which that peer's own flag guards",
            "compute_sharing_disabled",
        )

    def serving_lists(self) -> ServingLists:
        """The two lists, classified against the live registry every time so a
        firewall reload is honoured; a list the firewall refuses is a
        configuration error here too."""
        try:
            return self._core.firewall.classify_serving_lists(self.provider_types())
        except ValueError as e:
            raise GatewayConfigError(str(e)) from e

    def peer_menu(self) -> Dict[str, List[Dict[str, Any]]]:
        """What each peer serves us, for the peers the door can reach: the
        provider rows a `PROVIDERS_RESPONSE` left in `peer_metadata`, kept
        only for peers connected right now on a proved connection.
        `peer_metadata` outlives the connection, so without the second filter
        the menu would list what the door would then refuse."""
        metadata = getattr(self._core, "peer_metadata", None) or {}
        menu: Dict[str, List[Dict[str, Any]]] = {}
        for peer_id, meta in metadata.items():
            rows = [row for row in (meta or {}).get("providers") or [] if row.get("alias")]
            if rows and self._connection_type(peer_id) in PROVED_CONNECTION_TYPES:
                menu[peer_id] = rows
        return menu

    def peer_menu_at(self, peer_id: str) -> Optional[str]:
        """When the peer last told us its menu, on this node's clock."""
        metadata = getattr(self._core, "peer_metadata", None) or {}
        return (metadata.get(peer_id) or {}).get("providers_at")

    def peer_display_name(self, peer_id: str) -> Optional[str]:
        """The name the peer gave in its HELLO, or None where it gave none."""
        metadata = getattr(self._core, "peer_metadata", None) or {}
        return ((metadata.get(peer_id) or {}).get("name") or "").strip() or None

    def chat_menu(self) -> List[MenuEntry]:
        """Every chat model this door offers, in the order `/v1/models` lists
        them: this node's own while both switches are on, then each proved
        peer's under its own name.

        The one builder. `/v1/models` renders these entries and
        `get_gateway_client_lines` renders the same ones into the paste-ready
        blocks, so a client cannot be handed an id the menu would refuse.
        """
        entries: List[MenuEntry] = []
        if self.compute_sharing_on():
            lists = self.serving_lists()
            types = self.provider_types()
            entries = [
                MenuEntry(id=alias, owner=owner, alias=alias, label=alias,
                          context_window=self.local_context_window(alias))
                for owner, aliases in (("local", lists.local), ("vendor", lists.vendor))
                for alias in aliases
                if serves_chat(types.get(alias))
            ]
        for peer_id, rows in self.peer_menu().items():
            name = self.peer_display_name(peer_id)
            entries.extend(
                MenuEntry(
                    id=f"{REMOTE_PREFIX}{peer_id}:{row['alias']}",
                    owner="peer",
                    alias=row["alias"],
                    label=f"{row['alias']} ({name or peer_id[:20] + '…'})",
                    peer_id=peer_id,
                    peer_name=name,
                    row=row,
                    context_window=stated_context_window(row),
                )
                for row in rows
                if serves_chat(row.get("type"))
            )
        return entries

    def local_row_extras(self, alias: str) -> Dict[str, Any]:
        """`tariff`, `settings`, `context_window` and the engine's state for one of this
        node's aliases.

        The same keys a peer's row carries (DPTP §3.5), so an IDE client reads
        one shape for both kinds of row. The loopback caller is this node
        (`caller`), so the tariff resolved for it is what this node declares for
        the alias — what it would quote a peer, not a bill for a call made here.
        The window is `local_context_window`'s answer, the one reader the menu
        entry uses too, and absent when it answers None.
        """
        core = self._core
        node_id = getattr(getattr(core, "p2p_manager", None), "node_id", None)
        llm_manager = getattr(core, "llm_manager", None)
        providers = getattr(llm_manager, "providers", None) or {}
        extras: Dict[str, Any] = {}
        tariff = core.menu_tariff(alias, node_id)
        if tariff is not None:
            extras["tariff"] = tariff
        provider = providers.get(alias)
        settings = core.menu_settings(provider)
        if settings:
            extras["settings"] = settings
        window = self.local_context_window(alias)
        if window is not None:
            extras["context_window"] = window
        return {**extras, **_engine_state_extras(
            local_engine_state(provider), datetime.now(timezone.utc).isoformat())}

    def local_context_window(self, alias: str) -> Optional[int]:
        """What one conversation may occupy on one of this node's aliases.

        `alias_context_window`, the same resolution a `PROVIDERS_RESPONSE` row is
        built from, so the menu row, the `/v1/models` row and the peer's row
        cannot state three numbers. None for an alias no provider answers for
        and for a window nobody knows.
        """
        llm_manager = getattr(self._core, "llm_manager", None)
        if alias not in (getattr(llm_manager, "providers", None) or {}):
            return None
        return llm_manager.alias_context_window(alias)

    def max_image_bytes(self) -> int:
        """The most one image may weigh, decoded — `[vision] max_image_size_mb`.

        The same setting the P2P door enforces on an image pasted into a chat,
        read here rather than restated: a second number would be a second cap,
        and the one that matters is the one the wire already holds the peer
        route to."""
        return int(self._core.settings.get_vision_max_image_size_mb()) * 1024 * 1024

    def _connection_type(self, peer_id: str) -> Optional[str]:
        """The connection's own claim about itself, or None when the peer is
        not connected; a wrapper without the attribute is `"unknown"`, which
        is not proved."""
        peers = getattr(self._core.p2p_manager, "peers", None) or {}
        connection = peers.get(peer_id)
        if connection is None:
            return None
        return getattr(connection, "connection_type", "unknown")

    async def complete(
        self,
        alias: str,
        prompt: str,
        *,
        messages: Optional[List[Dict[str, Any]]] = None,
        system: Any = "",
        tools: Optional[List[Dict[str, Any]]] = None,
        images: Optional[List[Dict[str, Any]]] = None,
        reasoning_effort: Optional[str] = None,
        effort_field: str = "reasoning_effort",
        on_chunk: Optional[Callable[..., Any]] = None,
        on_reasoning: Optional[Callable[..., Any]] = None,
        request_id: Optional[str] = None,
    ) -> Completion:
        """One call on one alias. `messages` is the conversation un-flattened,
        in the Anthropic shape: the local route goes through
        `LLMManager.query_messages`, and the providers see the turns, the
        `tools` beside them, and hand each chunk to `on_chunk` as it is made.
        The peer route sends the same four beside the prompt (DPTP v1.7) and
        feeds `on_chunk` from the host's REMOTE_INFERENCE_CHUNK frames, so what
        a guest gets there is what a local caller gets. `prompt` still travels
        and still carries the same turns flattened, because an older host reads
        that and nothing else.

        `images` are the wire's image dicts (`base64`, `mime_type` — DPTP
        §3.4), the flat copy of the `image` blocks that stand in the user turns
        of `messages`. On the local route a request without tools takes
        `LLMManager.query` with them, the vision entry point, which answers
        whole; a request with tools takes `query_messages` with the turns,
        images in place, which is the one path that carries both — refused
        here, by the predicate that call will ask, when the alias's provider
        has no tool path or cannot see. The peer route sends them the same
        way: beside tools in their turns and nowhere else, only to a host
        whose menu row says `serves_images_with_tools`; without tools on the
        flat list, the turns stripped of them.
        `reasoning_effort` is the word the client wrote, unfolded: the alias is
        resolved first and the word is then checked against *that* alias's
        vocabulary — the menu row's `reasoning_words` on the peer route, this
        node's `declared_reasoning_words` on the local one, and the shared scale
        only where the alias named no words of its own. What passes travels
        unchanged: to the provider on the local route, to the host on the peer
        route, which caps it and returns what it served. `effort_field` is what
        the client called the field, so a refusal names it back.

        `on_reasoning` is handed the reasoning as the provider has it, on the
        local route. On the peer route it is not called, because a chunk carries
        text alone: the reasoning is `Completion.thinking`, off the final frame."""
        # The route first: `compute.enabled` is about what this node gives, so
        # it stands in front of this node's own aliases and not in front of a
        # peer's, which the peer's own flag guards.
        remote = parse_remote_name(alias)
        if remote is not None:
            return await self._complete_via_peer(
                alias, *remote, prompt, request_id=request_id,
                messages=messages, system=system, tools=tools,
                images=images, reasoning_effort=reasoning_effort,
                effort_field=effort_field, on_chunk=on_chunk,
            )
        self.refuse_unless_compute_sharing(alias)
        try:
            lists = self.serving_lists()
        except GatewayConfigError as e:
            raise GatewayError(503, f"the gateway's serving lists are refused: {e}", "serving_lists_refused")
        owner = lists.owner_of(alias)
        if owner is None:
            # Never the default provider: an alias outside the lists is not served (D5).
            dropped = " (it is listed, but its provider is absent from providers.json)" if any(
                a == alias for _, a in lists.absent) else ""
            raise GatewayError(
                404,
                f"model '{alias}' is not served: it is in neither compute.serving_local nor "
                f"compute.serving_vendor in privacy_rules.json{dropped}",
                "model_not_found",
            )
        providers = getattr(self._core.llm_manager, "providers", None) or {}
        if alias not in providers:
            raise GatewayError(503, f"model '{alias}' is listed but its provider is not loaded", "provider_unavailable")
        # A `local_whisper` alias is a legitimate entry in `compute.serving_local`
        # — the P2P door offers it to peers who hold transcription permission —
        # and it is not a chat model: refused here rather than at the provider,
        # which would fail after the caller had chosen it.
        refuse_a_transcription_alias(alias, (getattr(providers[alias], "config", None) or {}).get("type"))
        if images:
            self._refuse_images_the_alias_cannot_take(
                alias, providers[alias], images, tools, streaming=on_chunk is not None,
            )
        if reasoning_effort is not None:
            # The vocabulary first, the path second: the word this alias knows
            # is what the refusal about the path should name, and what the
            # provider is handed.
            reasoning_effort = _effort_the_alias_knows(
                reasoning_effort, declared_reasoning_words(providers[alias])[0],
                serves=f"model '{alias}'", what=effort_field,
            )
            self._refuse_effort_the_path_cannot_take(
                alias, providers[alias], reasoning_effort,
                tools=bool(tools), streaming=on_chunk is not None, images=bool(images),
            )
        if tools and not hasattr(providers[alias], "generate_with_tools"):
            # Refused, not quietly answered without them: a text answer to a
            # request that asked for tools breaks the loop on the client's side.
            provider_type = (getattr(providers[alias], "config", None) or {}).get("type") or "unknown"
            raise GatewayError(
                400,
                f"model '{alias}' cannot take tools: its provider type '{provider_type}' has no native "
                f"tool-calling path (generate_with_tools), and the request carries {len(tools)} tool(s); "
                "use an alias whose provider calls tools natively, or send the request without tools",
                "tools_unsupported",
            )

        ledger = self._ledger or default_ledger()
        caller = self.caller
        if owner == "vendor":
            currency = self._refuse_an_unpriced_vendor_alias(alias, providers[alias])
            await self._refuse_vendor_daily_capacity_exhausted(alias, providers[alias])
            money_quota = lists.quotas[alias]
            spent = ledger.spent_today(alias, caller=caller, caller_kind=CALLER_KIND, currency=currency)
            if spent >= money_quota:
                raise GatewayError(
                    429,
                    f"model '{alias}' is refused: {caller} has spent {spent:.4f} {currency} of its "
                    f"{money_quota:.2f} {currency} daily ceiling (compute.vendor_quotas); it is served "
                    "again after midnight UTC",
                    "insufficient_quota",
                )
            # Money bounds a vendor alias, not the card: no queue. The bound is
            # loose: `spent` is summed from rows `_call` appends after a call
            # returns, so requests this caller has running at once all pass on
            # the same figure and together overrun the ceiling by as many as run
            # in parallel. Nothing here bounds that today; the caller is this
            # node's own loopback client, and the peer door has the same gap
            # (A-VENDOR-KEY-HAS-NO-PARALLEL-CAP-SO-GUESTS-CAN-EXHAUST-THE-VENDORS-LIMIT-AND-OVERRUN-THE-CEILING).
            return await self._call(alias, owner, prompt, ledger, caller, request_id,
                                    messages=messages, system=system, tools=tools, on_chunk=on_chunk,
                                    on_reasoning=on_reasoning,
                                    images=images, reasoning_effort=reasoning_effort)

        # The call stands on its local alias from acceptance until it is answered, and a served
        # one leaves the client's window behind it (ADR-044, the card queue, rules 1 and 6). Its
        # order is the card queue, then the semaphore, then the call (rule 8), so a client does
        # not wait for the card while it sits on the semaphore a peer's next call needs. Peers
        # never wait in that queue, so nothing on the semaphore waits for anything behind it.
        local_alias = alias if runs_on_a_local_engine(providers[alias]) else None
        async with card_held_for(local_alias, "accepted_request", caller=caller):
            if local_alias is not None and swap_policy()[0]:
                await self._wait_for_the_card(alias, providers[alias])
            if local_alias is not None:
                # Its place in the slot queue after the card and before the semaphore (ADR-044,
                # amendment 2026-11-17, the slot queue, point 8); held until its hold ends.
                await self._wait_for_the_slot(alias, providers[alias])
            timeout = float(self._core.settings.get_remote_inference_timeout())
            try:
                await asyncio.wait_for(self._inference_lock.acquire(), timeout=timeout)
            except asyncio.TimeoutError:
                raise GatewayError(
                    503,
                    f"the card is busy: model '{alias}' did not become free within {timeout:.0f}s "
                    "([connection] remote_inference_timeout)",
                    "card_busy",
                )
            try:
                completion = await self._call(alias, owner, prompt, ledger, caller, request_id,
                                              messages=messages, system=system, tools=tools, on_chunk=on_chunk,
                                              on_reasoning=on_reasoning,
                                              images=images, reasoning_effort=reasoning_effort)
                if local_alias is not None:
                    note_caller_call(local_alias, caller)
                return completion
            finally:
                self._inference_lock.release()

    async def _wait_for_the_card(self, alias: str, provider: Any) -> None:
        """The alias on the card and this call through its queue, before the semaphore (rule 8).
        A start that fails here says what it says inside `_call`; a refusal of the queue is the
        503 of a state that ends by itself (rule 15), not an upstream failure."""
        try:
            await provider.supervisor.ensure_running()
        except InsufficientHostResourcesError as e:
            raise self._insufficient_host_resources(alias, e)
        except CardQueueRefusal as e:
            raise self._provider_unavailable(alias, e)
        except Exception as e:
            logger.warning("Gateway start of '%s' failed: %s", alias, e)
            raise GatewayError(502, f"provider '{alias}' failed: {e}", "upstream_error")

    async def _wait_for_the_slot(self, alias: str, provider: Any) -> None:
        """This call's place in the slot queue, by its hold: it waits behind another conversation's
        turn within its card deadline, and the slot's refusal is the card queue's 503."""
        try:
            async with in_the_slot_queue(provider):
                pass
        except CardQueueRefusal as e:
            raise self._provider_unavailable(alias, e)

    @staticmethod
    def _provider_unavailable(alias: str, refusal: CardQueueRefusal) -> GatewayError:
        return GatewayError(503, f"model '{alias}' is refused: {refusal}", "provider_unavailable")

    @staticmethod
    def _insufficient_host_resources(alias: str, refusal: InsufficientHostResourcesError) -> GatewayError:
        logger.warning("Gateway start of '%s' refused by host pre-start resource threshold: %s", alias, refusal)
        return GatewayError(
            503,
            f"model '{alias}' cannot start right now: this host does not currently have enough free resources "
            "(host owner threshold setting; retrying will not resolve it)",
            "insufficient_host_resources",
        )

    def _refuse_an_unpriced_vendor_alias(self, alias: str, provider: Any) -> str:
        """The currency a vendor alias's ceiling is counted in; an alias this
        node cannot price is refused, not served free.

        The ceiling is money, and money is counted from the rows' amounts in
        its currency; an alias whose rows carry none can never reach it,
        and `vendor_quotas` would guard nothing (Ark's review of `11b1de5c`,
        2026-09-14). The currency comes from the provider
        (`pricing.vendor_ceiling_currency`). `unrated`, not the spent
        ceiling's word: waiting adds no rate, so this is a 503 the owner
        clears and not a 429 the client retries.
        """
        model = getattr(provider, "model", None)
        currency = vendor_ceiling_currency(alias, provider)
        if currency is not None:
            return currency
        logger.warning(
            "Vendor alias '%s' (model %s) has no rate in this node's pricing tables, so its "
            "spend cannot be counted against compute.vendor_quotas; it is refused rather than "
            "served without a meter", alias, model,
        )
        raise GatewayError(
            503,
            f"model '{alias}' is refused: it is a vendor alias in compute.serving_vendor, and "
            f"this node has no rate for it (model {model!r}), so what it spends cannot be "
            "counted against its daily ceiling in compute.vendor_quotas — an unpriced alias is "
            "refused rather than served against a ceiling that would read zero for ever",
            "unrated",
        )

    async def _refuse_vendor_daily_capacity_exhausted(self, alias: str, provider: Any) -> None:
        """The vendor's own daily money gate (ADR-041 D5, amendment
        2026-09-29): on a subscription key, `compute.vendor_quotas`'s money
        ceiling never trips (its rows are `list_price_reference`), but the
        vendor's own wallet can still be exhausted for the day, and that binds
        the owner's own gateway call too. Reads the provider's cached
        `get_balance()` — no extra HTTP request. A provider with no
        `get_balance`, or one that cannot read it right now, is not refused
        here: this is the vendor's stop, not this node's, and an unread state
        is not evidence of it.
        """
        get_balance = getattr(provider, "get_balance", None)
        if get_balance is None:
            return
        try:
            balance = await get_balance()
        except Exception:
            logger.error(
                "Gateway: get_balance() failed for '%s'; the vendor daily-capacity gate cannot "
                "be read", alias, exc_info=True,
            )
            return
        refusal = guest_vendor_quota_refusal(
            alias=alias,
            caller=self.caller,
            billing_mode=(balance or {}).get("billing_mode"),
            quota=(balance or {}).get("quota"),
            ledger=self._ledger or default_ledger(),
            account_id_of={},
            request_quotas={},
            token_quotas={},
            owner_reserve={},
            is_owner_caller=True,
        )
        if refusal is not None:
            raise GatewayError(
                429, refusal["message"], refusal["code"], refusal.get("retry_after_sec"),
            )

    def _refuse_images_the_alias_cannot_take(
        self, alias: str, provider: Any, images: List[Dict[str, Any]], tools: Optional[List[Dict[str, Any]]],
        *, streaming: bool,
    ) -> None:
        """An image on this node's own alias: the provider must say it does
        vision, and beside tools it must also have the one entry point that
        carries both. That second question is `entry_point_for`'s, the one
        `query_messages` asks before the call, so the door and the call cannot
        disagree about which requests go through."""
        if tools:
            _, entry_point = entry_point_for(provider, tools=True, streaming=streaming, images=True)
            if entry_point is not None:
                return
            provider_type = (getattr(provider, "config", None) or {}).get("type") or "unknown"
            if getattr(provider, "generate_with_tools", None) is None:
                missing = (f"its provider type '{provider_type}' has no native tool-calling path "
                           "(generate_with_tools)")
            else:
                missing = (f"its provider type '{provider_type}' calls tools, but says it cannot see "
                           "images (supports_vision)")
            raise GatewayError(
                400,
                f"model '{alias}' cannot take {len(images)} image(s) and {len(tools)} tool(s) in one call: "
                f"{missing}; send it to an alias that does both, or the request without one of them",
                "tools_unsupported",
            )
        supports_vision = getattr(provider, "supports_vision", None)
        if callable(supports_vision) and not supports_vision():
            model = getattr(provider, "model", "unknown")
            raise GatewayError(
                400,
                f"model '{alias}' ({model}) has no vision path, and the request carries {len(images)} "
                "image(s); send it to a vision-capable alias, or without images",
                "vision_unsupported",
            )

    def _refuse_effort_the_path_cannot_take(
        self, alias: str, provider: Any, effort: str, *, tools: bool, streaming: bool, images: bool,
    ) -> None:
        """The effort word must reach the provider entry point this request will
        actually take: the three entry points did not grow the parameter
        together, and a word the path cannot carry is refused rather than
        dropped. Which words the alias knows was settled before this by
        `_effort_the_alias_knows` — one check, one list."""
        if images and not tools:
            path, entry_point = "generate_with_vision", getattr(provider, "generate_with_vision", None)
        else:
            # Beside tools the images ride in the turns, on the tools path.
            path, entry_point = entry_point_for(provider, tools=tools, streaming=streaming, images=images)
        if accepts_reasoning_effort(entry_point):
            return
        provider_type = (getattr(provider, "config", None) or {}).get("type") or "unknown"
        raise GatewayError(
            400,
            f"model '{alias}' cannot be asked for reasoning effort '{effort}' on this request: its "
            f"provider type '{provider_type}' takes no effort on the path this request needs ({path}); "
            "send the request without an effort, or to an alias whose provider takes one there",
            "reasoning_effort_unsupported",
        )

    def _served_effort(self, alias: str, result: Dict[str, Any]) -> Optional[str]:
        """The word the local row names: the rung the call actually ran on.

        The provider's own word first, because it is the only one read off the
        body that was sent. A class that declares no effort channel names no
        rung at all. Otherwise the door answers: the word it passed, resolved
        onto the alias's ladder, or `effective_reasoning_default` where the
        caller asked for nothing — the same helper the alias's menu row quotes
        and the peer door serves, so all three name one rung. None is «not
        knowable here», never `off`.
        """
        reported = result.get("provider_served_effort")
        if reported:
            return reported
        door_word = result.get("served_effort")
        provider = (getattr(self._core.llm_manager, "providers", None) or {}).get(alias)
        if provider is None:
            return door_word
        if declared_reasoning_words(provider)[0] == []:
            # No effort reaches this alias's engine, so nothing here names a
            # rung — least of all the word its configuration carries, which this
            # provider never reads.
            return None
        if door_word is not None:
            return reasoning_word_for(provider, door_word) or door_word
        return effective_reasoning_default(provider)

    async def _call(
        self,
        alias: str,
        owner: str,
        prompt: str,
        ledger: NodeLedger,
        caller: str,
        request_id: Optional[str],
        *,
        messages: Optional[List[Dict[str, Any]]] = None,
        system: Any = "",
        tools: Optional[List[Dict[str, Any]]] = None,
        images: Optional[List[Dict[str, Any]]] = None,
        reasoning_effort: Optional[str] = None,
        on_chunk: Optional[Callable[..., Any]] = None,
        on_reasoning: Optional[Callable[..., Any]] = None,
    ) -> Completion:
        # Clocked after any wait: the price depends on the hour the call is made (D3).
        started_at = datetime.now(timezone.utc)
        clock = time.monotonic()
        effort_kwargs = {"reasoning_effort": reasoning_effort} if reasoning_effort is not None else {}
        # What came back, for the row of a call that does not finish. The reasoning is
        # read here whether or not this form hands it to its client: it was paid for.
        seen_text: List[str] = []
        seen_reasoning: List[str] = []
        stream_kwargs: Dict[str, Any] = {}
        if on_chunk is not None:
            async def chunk_seen(text: str, conversation_id: Any = None) -> None:
                seen_text.append(text or "")
                await on_chunk(text, conversation_id)

            async def reasoning_seen(text: str, conversation_id: Any = None) -> None:
                seen_reasoning.append(text)
                if on_reasoning is not None:
                    await on_reasoning(text, conversation_id)

            stream_kwargs = {"on_chunk": chunk_seen, "on_reasoning": reasoning_seen}
        try:
            if images and not tools:
                # Without tools an image takes `query`, the door with the
                # vision entry point, and it answers whole: a stream over this
                # route is the one chunk the shape layer writes from the
                # finished text. Beside tools it takes `query_messages` below,
                # the images standing in the turns.
                result = await self._core.llm_manager.query(
                    prompt, provider_alias=alias, return_metadata=True, images=images, **effort_kwargs,
                )
            elif messages is None:
                result = await self._core.llm_manager.query(
                    prompt, provider_alias=alias, return_metadata=True, **effort_kwargs,
                )
            else:
                result = await self._core.llm_manager.query_messages(
                    messages, system=system, tools=tools or None,
                    provider_alias=alias, return_metadata=True, reasoning_effort=reasoning_effort,
                    **stream_kwargs,
                )
        except asyncio.CancelledError:
            # A vendor had the prompt whatever came back; a local call with nothing
            # back spent no money, and nothing is known of it.
            if owner == "vendor" or seen_text or seen_reasoning:
                try:
                    estimate = await self._core.llm_manager.estimated_usage(
                        alias, prompt, "".join(seen_text), "".join(seen_reasoning),
                    )
                    estimate["served_effort"] = normalize_reasoning_effort(reasoning_effort)
                    self._write_local_row(alias, ledger, caller, request_id, estimate, started_at,
                                          time.monotonic() - clock)
                except Exception:
                    logger.error("Usage row for an ended gateway call on '%s' was not built", alias, exc_info=True)
            raise
        except Exception as e:
            logger.warning("Gateway call on '%s' failed: %s", alias, e)
            host_res = insufficient_host_resources_in(e)
            if host_res is not None:
                raise self._insufficient_host_resources(alias, host_res)
            refusal = card_queue_refusal_in(e)
            if refusal is not None:
                # The child went away while the client sat on the semaphore (rule 15).
                raise self._provider_unavailable(alias, refusal)
            raise GatewayError(502, f"provider '{alias}' failed: {e}", "upstream_error")
        duration_s = time.monotonic() - clock

        request_id, billing, price = self._write_local_row(alias, ledger, caller, request_id, result,
                                                           started_at, duration_s)
        tool_calls = [call for call in result.get("tool_calls") or [] if isinstance(call, dict)]
        # After the row: what the model made is what was measured, the note is the door's.
        text, tool_calls, cut_note = _without_the_cut_call(
            request_id, result.get("finish_reason"), result.get("response") or "", tool_calls,
            result.get("unreadable_arguments") or {}, result.get("max_tokens"),
        )
        return Completion(
            request_id=request_id, alias=alias, owner=owner, route="local", model=result.get("model"),
            text=text, cut_note=cut_note,
            prompt_tokens=result.get("prompt_tokens"), completion_tokens=result.get("response_tokens"),
            thinking_tokens=result.get("thinking_tokens"),
            started_at=started_at, duration_s=duration_s, billing=billing,
            cost_amount=price["cost_amount"], cost_currency=price["cost_currency"],
            finish_reason=_finish_reason(result.get("finish_reason"), tool_calls),
            output_includes_thinking=result.get("output_includes_thinking", "unknown"),
            tool_calls=tool_calls,
            thinking=_reasoning_text(result.get("thinking"), result.get("response")),
            # The number the row above took from the same dict.
            cached_tokens=result.get("cached_tokens"),
        )

    def _write_local_row(
        self, alias: str, ledger: NodeLedger, caller: str, request_id: Optional[str],
        result: Dict[str, Any], started_at: datetime, duration_s: float,
    ) -> Tuple[str, str, Dict[str, Any]]:
        """One usage row for one call on this node's own alias, and `(id, billing, price)`."""
        model = result.get("model")
        prompt_tokens = result.get("prompt_tokens")
        completion_tokens = result.get("response_tokens")
        # The provider's own price where it gave one (`llm_manager.reported_cost`
        # copies it into `result`), otherwise the provider type's.
        provider = (getattr(self._core.llm_manager, "providers", None) or {}).get(alias)
        price = price_call(
            provider_type=(getattr(provider, "config", None) or {}).get("type"),
            alias=alias, model=model, prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
            reported=result, at=started_at,
        )
        billing = price.pop("billing")
        request_id = request_id or str(uuid.uuid4())
        try:
            row = usage_row(
                request_id=request_id,
                caller=caller,
                caller_kind=CALLER_KIND,
                alias=alias,
                model=model,
                route="local",
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                thinking_tokens=result.get("thinking_tokens"),
                # The engine's counts where the provider reported any; the
                # door's recount, which never saw the template or an image,
                # only where it did not.
                counts_source=result.get("counts_source", "ours"),
                output_includes_thinking=result.get("output_includes_thinking", "unknown"),
                # Whether that thinking count was counted or estimated, as the
                # door was told; None where nobody said.
                thinking_source=result.get("thinking_source"),
                # The rung this call ran on, not the word that asked for it;
                # no peer is in this row to prove.
                served_effort=self._served_effort(alias, result),
                started_at=started_at,
                duration_s=duration_s,
                billing=billing,
                **price,
                # The engine's word on the call, as `llm_manager` read it from
                # the provider's usage (`reported_engine`).
                **{name: result.get(name) for name in ENGINE_FIELDS},
                # `query` returns no `tool_calls` key and leaves that column
                # null; `query_messages` always returns the list it parsed.
                **response_counts(result.get("response"), result.get("tool_calls")),
            )
        except Exception:
            # The answer exists and is returned; the missing row is findable by id.
            logger.error("Usage row for gateway request %s was not built", request_id, exc_info=True)
        else:
            ledger.append(row)
        return request_id, billing, price

    async def _complete_via_peer(
        self,
        name: str,
        peer_id: str,
        remote_alias: str,
        prompt: str,
        *,
        request_id: Optional[str] = None,
        messages: Optional[List[Dict[str, Any]]] = None,
        system: Any = "",
        tools: Optional[List[Dict[str, Any]]] = None,
        images: Optional[List[Dict[str, Any]]] = None,
        reasoning_effort: Optional[str] = None,
        effort_field: str = "reasoning_effort",
        on_chunk: Optional[Callable[..., Any]] = None,
    ) -> Completion:
        """The peer route: connected, proved, on the menu, one call, one row.

        No local lock and no local quota on purpose: the card the call runs on
        and the key it may spend are the host's, and the host serialises and
        refuses on its own side. Every refusal here is named and none falls
        back to a local alias (D2). The menu row is the peer's own word about
        what its alias can do, so what it denies is refused here rather than
        sent to be dropped on the far side.

        The row is built from the answer and from nothing streamed: chunks
        reach `on_chunk` and are never counted (DPTP §3.4). A host that sends
        none answers whole, and the shape layer writes the one chunk it always
        wrote.
        """
        connection_type = self._connection_type(peer_id)
        if connection_type is None:
            raise GatewayError(503, f"peer {peer_id} is not connected", "peer_unavailable")
        if connection_type not in PROVED_CONNECTION_TYPES:
            raise GatewayError(
                503,
                f"peer {peer_id} is not on a proved connection: it is connected over "
                f"{connection_type!r}, and peer inference is served over direct TLS only, "
                "where the peer's key has been proved (ADR-041 D2)",
                "peer_unproved",
            )
        menu = self.peer_menu().get(peer_id) or []
        row = next((entry for entry in menu if entry.get("alias") == remote_alias), None)
        if row is None:
            # The hint names what a chat call may name: the same `serves_chat`
            # predicate that keeps a transcription-only row off `/v1/models`
            # and refuses it below. Built from the peer's raw rows, the hint
            # sent a guest that followed it to a second 404
            # (THE-404-FOR-AN-UNSERVED-ALIAS-LISTS-THE-HOSTS-RAW-MENU).
            served = ", ".join(
                entry["alias"] for entry in menu if serves_chat(entry.get("type"))
            ) or "nothing yet"
            raise GatewayError(
                404,
                f"peer {peer_id} does not serve alias '{remote_alias}' to this node; "
                f"its menu lists: {served}",
                "model_not_found",
            )
        # The host offers two kinds of row on one list — the alias it serves for
        # inference and the one it serves for transcription, each behind its own
        # permission (`service.menu_for_peer`). Only the first answers a chat
        # completion, and the row says which it is.
        refuse_a_transcription_alias(name, row.get("type"), served_by=peer_id)
        # Every picture in the turns, a tool's returned screenshot included:
        # beside tools each of them rides in its turn, and a host that cannot
        # carry that drops any of them alike.
        images_in_turns = image_blocks_in_turns(messages)
        if tools and images_in_turns and row.get("serves_images_with_tools") is not True:
            # Fail-closed, unlike `supports_vision` below: a row that says
            # nothing is an older host, and an older host may take image blocks
            # beside tools to a converter that drops them without a word. The
            # sentence differs from the one this refusal used to carry, so a
            # reader can tell which guest refused.
            raise GatewayError(
                400,
                f"peer {peer_id} does not say it serves '{remote_alias}' with images beside tools — its "
                f"menu row does not say serves_images_with_tools (an older host, or an alias that "
                f"cannot see or call tools) — and the request carries {images_in_turns} image(s) and "
                f"{len(tools)} tool(s); ask that peer for an alias whose row says it, or send the "
                "request without one of them",
                "tools_unsupported",
            )
        if tools and not row.get("supports_tools"):
            # An optimisation over the host's own refusal, not a second gate:
            # the round trip is saved, and a row that says nothing is read as a
            # no, because every host that can serve tools says so.
            raise GatewayError(
                400,
                f"peer {peer_id} serves '{remote_alias}' without tools — its menu row does not say "
                f"supports_tools — and the request carries {len(tools)} tool(s); ask that peer for an "
                "alias whose provider calls tools natively, or send the request without tools",
                "tools_unsupported",
            )
        if images and "supports_vision" in row and not row.get("supports_vision"):
            raise GatewayError(
                400,
                f"peer {peer_id} serves '{remote_alias}' without vision — its menu row says "
                f"supports_vision is false — and the request carries {len(images)} image(s); "
                "ask that peer for a vision-capable alias, or send the request without images",
                "vision_unsupported",
            )
        # The menu row is the vocabulary: `reasoning_words` lists the rungs the
        # host's model named, and the word is matched against them as written —
        # the guest chose on this list, and a fold onto the shared scale would
        # refuse the very word the row advertises. Where the row names none,
        # the shared scale stands in. `off` is the foot of every ladder.
        menu_words = row.get("reasoning_words")
        reasoning_effort = _effort_the_alias_knows(
            reasoning_effort, menu_words if isinstance(menu_words, list) else None,
            serves=f"peer {peer_id}'s alias '{remote_alias}'", what=effort_field,
        )

        timeout = float(self._core.settings.get_remote_inference_timeout())
        # Clocked before the send: the row's duration is the round trip as this node saw it.
        started_at = datetime.now(timezone.utc)
        clock = time.monotonic()
        if tools and images_in_turns:
            # Beside tools the pictures stay in their turns and travel nowhere
            # else: the host's tools path reads them there, and the flat field
            # beside tools is what a host refuses.
            wire_turns, wire_images = messages, None
        else:
            # Without tools the images travel once, on `images`, to the host's
            # vision entry point, and the turns go as every host reads them —
            # without image blocks.
            wire_turns = _turns_without_images(messages) if messages else None
            wire_images = images or None
        try:
            result = await self._core.p2p_coordinator.request_inference_from_peer(
                peer_id, prompt, provider=remote_alias, images=wire_images,
                reasoning_effort=reasoning_effort, timeout=timeout,
                messages=wire_turns or None,
                system=system or None, tools=tools or None,
                on_chunk=on_chunk, request_id=request_id,
            )
        except ConnectionError as e:
            raise GatewayError(503, f"peer {peer_id} is not connected: {e}", "peer_unavailable")
        except ValueError as e:
            # The frame cap, raised at the origin by `write_message` before a
            # byte left this node (DPTP §2): tools and images together can pass
            # it, and the caller must be told which door it hit.
            raise GatewayError(
                413,
                f"the request to peer {peer_id} does not fit one DPTP frame: {e}",
                "request_too_large",
            )
        except TimeoutError:
            raise GatewayError(
                504,
                f"peer {peer_id} did not answer within {timeout:g}s ([connection] remote_inference_timeout)",
                "peer_timeout",
            )
        except PeerRefused as e:
            # The host's own refusal, and since v1.7 it names why. The word is
            # answered with the status the cause deserves, so that a client can
            # act: its own bad request is a 400 it must fix, a model it cannot
            # have is a 404, a door shut against it is a 403 it must ask a
            # person about, a host that cannot serve the alias at all until its
            # owner acts is a 503, and only a refusal nobody here can place
            # stays the 502 every refusal used to be. The host's own text travels
            # whichever status it lands on, and the code the client reads is
            # the host's own word — one vocabulary across the hop, not two.
            status = {
                # The guest's own request, refused before the host spent anything.
                "invalid_value": 400,
                "tools_unsupported": 400,
                # Not on that peer's menu.
                "model_not_found": 404,
                # The host's door, not the request: a person decides these.
                "not_allowed": 403,
                "identity_unproved": 403,
                "onward_sharing_refused": 403,
                # The host's money, spent for today: the guest may come back
                # tomorrow, which is what 429 says and 502 does not.
                "insufficient_quota": 429,
                # The host's own configuration, and waiting does not change it:
                # no rate for the alias, or serving lists that cannot be read.
                # 503 without `Retry-After`, because 429 would put an
                # auto-retrying client in a loop nobody here can end.
                "unrated": 503,
                "misconfigured": 503,
                # The host's local engine cannot take a peer now - loading, not
                # running, or its cache held by the owner (ADR-044 point 9).
                # A 503 the client may retry later; this route never retries it.
                "provider_unavailable": 503,
                # The host's engine is loading its model (DPTP v1.9): the same
                # 503 and, like it, no `Retry-After` - the host does not know
                # when the load ends. A guest agent waits it out; this route
                # does not.
                "provider_loading": 503,
                # Host RAM, Windows commit, or primed CPU cores fell below the
                # host owner's `[local_engines]` pre-start threshold; do not retry.
                "insufficient_host_resources": 503,
            }.get(e.code)
            if status is None:
                raise GatewayError(502, f"peer {peer_id} refused: {e}", "peer_refused")
            raise GatewayError(
                status, f"peer {peer_id} refused: {e}", e.code,
                getattr(e, "retry_after_sec", None),
            )
        except RuntimeError as e:
            # A refusal from a host that predates the code, or from any other
            # caller in this tree that still raises the bare error.
            raise GatewayError(502, f"peer {peer_id} refused: {e}", "peer_refused")
        duration_s = time.monotonic() - clock

        result = result if isinstance(result, dict) else {"response": str(result or "")}
        text = result.get("response") or ""
        tool_calls = [call for call in result.get("tool_calls") or [] if isinstance(call, dict)]
        model = result.get("model") or remote_alias
        prompt_tokens = result.get("prompt_tokens")
        completion_tokens = result.get("response_tokens")
        if prompt_tokens and completion_tokens:
            counts_source = "engine"
            # The host's word about its own count, checked here: the wire can carry anything.
            output_includes_thinking = stated_output_includes_thinking(
                result.get("output_includes_thinking", "unknown"), peer=peer_id, log=logger,
            )
        else:
            counts_source = "ours"
            prompt_tokens, completion_tokens = self._count_here(prompt, text, model)
            # Counted here over the visible text, which the host had already
            # separated from its thinking; the label is this node's to set.
            output_includes_thinking = "excludes"
        # The host's billing model travels on the wire when it counted; absent
        # — a host older than the field — it is this node's table, asked with
        # the provider type the host's menu row names, so a typed alias is not
        # classified by its name. The host's own cost does not travel and is
        # not copied: this node ran nothing and prices nothing, so the row's
        # cost stays null (D3). What it owes is the owner's tariff, copied as
        # one group or not at all.
        billing = result.get("billing") or get_billing_model(
            remote_alias, model, provider_type=row.get("type"),
        )
        tariff = {name: result.get(name) for name in TARIFF_FIELDS}
        if any(tariff[name] is None for name in TARIFF_FIELDS[:4]):
            tariff = {}
        # The id that went on the wire: the door's where a door minted one, for
        # its client has already seen that id on the first chunk, and the
        # coordinator's otherwise. The host's row joins this one on it. The two
        # cannot differ: `RemoteInferenceResponseHandler` settles the pending
        # future found under the id in the payload and echoes that same id here,
        # so an answer naming another id settles nothing and never arrives.
        request_id = request_id or result.get("request_id") or ""
        try:
            row = usage_row(
                request_id=request_id,
                caller=self.caller,
                caller_kind=CALLER_KIND,
                alias=remote_alias,
                model=model,
                route="peer",
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                thinking_tokens=result.get("thinking_tokens"),
                counts_source=counts_source,
                output_includes_thinking=output_includes_thinking,
                # The host's word for where its thinking count came from, checked
                # here as its convention is: the wire can carry anything.
                thinking_source=stated_thinking_source(
                    result.get("thinking_source"), peer=peer_id, log=logger,
                ),
                # The host's word after its clamp, copied from the wire.
                served_effort=result.get("served_effort"),
                # Whose card ran it: the alias alone names no host, and two
                # peers serving `ollama_local` would read as one line. With it
                # the reader keys this row `remote:<peer>:<alias>` and can say
                # what is owed and to whom (D3, amendment 2026-09-14).
                served_by=peer_id,
                # The connection this call was gated on above, not one read
                # again here: a peer that dropped mid-call does not unprove the
                # call that was made.
                peer_proved=True,
                peer_connection_type=connection_type,
                started_at=started_at,
                duration_s=duration_s,
                billing=billing,
                **tariff,
                # The host's provider's stop word, the one engine field the wire
                # carries; a non-string is dropped, not left to void the row.
                finish_reason=_wire_finish_reason(result.get("finish_reason")),
                # What reached this node; a host older than DPTP v1.7 sends no
                # `tool_calls`, and that column stays null.
                **response_counts(result.get("response"), result.get("tool_calls")),
            )
        except Exception:
            logger.error("Usage row for gateway request %r via peer %s was not built", request_id, peer_id, exc_info=True)
        else:
            (self._ledger or default_ledger()).append(row)
        # The host's wire carries no mark and no ceiling: a cut call reaches here as `{}`.
        shown_text, tool_calls, cut_note = _without_the_cut_call(
            request_id, result.get("finish_reason"), text, tool_calls, {}, None,
        )
        return Completion(
            request_id=request_id, alias=name, owner=peer_id, route="peer", model=model, text=shown_text,
            cut_note=cut_note,
            prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
            thinking_tokens=result.get("thinking_tokens"),
            started_at=started_at, duration_s=duration_s, billing=billing, cost_amount=None,
            output_includes_thinking=output_includes_thinking,
            finish_reason=_finish_reason(result.get("finish_reason"), tool_calls),
            tool_calls=tool_calls,
            thinking=_reasoning_text(result.get("thinking"), text),
        )

    def _count_here(self, prompt: str, text: str, model: str) -> Tuple[int, int]:
        """Counts for a host that sent none, as the adapter counts on its peer
        route: the node's tokenizer when it has one, else four characters a token."""
        counter = getattr(self._core.llm_manager, "token_count_manager", None)
        if counter is not None:
            try:
                return counter.count_tokens(prompt, model), counter.count_tokens(text, model)
            except Exception as e:
                logger.debug("Local token count for %s failed, estimating: %s", model, e)
        return len(prompt) // 4, len(text) // 4


# --- the OpenAI shape ------------------------------------------------------------


def _error(status: int, message: str, code: str = "", retry_after_sec: Optional[float] = None) -> web.Response:
    body = {"error": {"message": message, "type": _ERROR_TYPES.get(status, "server_error"), "code": code or None}}
    headers = {"Retry-After": str(int(retry_after_sec))} if retry_after_sec is not None else None
    return web.json_response(body, status=status, headers=headers)


def _output_tokens(completion: Completion) -> Tuple[int, Optional[int]]:
    """`(output total, reasoning share)` as both shapes define the counter:
    reasoning inside the total, the share beside it. `excludes` adds the
    thinking count; `includes` and `unknown` send the count as it came —
    on `unknown` adding would assume what this field exists to state."""
    count = completion.completion_tokens or 0
    thinking = completion.thinking_tokens
    if completion.output_includes_thinking == "excludes":
        return count + (thinking or 0), thinking
    return count, thinking


def _cached(completion: Completion) -> Optional[int]:
    """The cache hit as a whole count inside the prompt, or None: a hit larger
    than its prompt is not a split a client could subtract."""
    hit = completion.cached_tokens
    if isinstance(hit, bool) or not isinstance(hit, int) or hit < 0:
        return None
    if hit > (completion.prompt_tokens or 0):
        return None
    return hit


def _usage(completion: Completion) -> Dict[str, Any]:
    prompt = completion.prompt_tokens or 0
    output, reasoning = _output_tokens(completion)
    usage: Dict[str, Any] = {
        "prompt_tokens": prompt,
        "completion_tokens": output,
        "total_tokens": prompt + output,
        "completion_tokens_details": {"reasoning_tokens": reasoning or 0},
    }
    # Inside `prompt_tokens`, as OpenAI defines it; absent when not measured.
    hit = _cached(completion)
    if hit is not None:
        usage["prompt_tokens_details"] = {"cached_tokens": hit}
    return usage


def _openai_finish_reason(completion: Completion) -> str:
    return completion.finish_reason or "stop"


def _openai_tool_calls(completion: Completion) -> List[Dict[str, Any]]:
    """The calls as the OpenAI wire writes them: `arguments` is a JSON string
    there and an object inside (the `input` of a `tool_use` block)."""
    return [
        {
            "id": call.get("id") or f"call_{index}",
            "type": "function",
            "function": {"name": call.get("name") or "", "arguments": json.dumps(call.get("input") or {})},
        }
        for index, call in enumerate(completion.tool_calls)
    ]


def _chat_completion_json(completion: Completion) -> Dict[str, Any]:
    # `model` echoes the alias the client asked for, which is what it matches on.
    message: Dict[str, Any] = {"role": "assistant", "content": completion.text}
    if completion.tool_calls:
        # `null` content beside the calls when the model said nothing, as OpenAI writes it.
        message["content"] = completion.text or None
        message["tool_calls"] = _openai_tool_calls(completion)
    if completion.thinking:
        message["reasoning_content"] = completion.thinking
    return {
        "id": f"chatcmpl-{completion.request_id}",
        "object": "chat.completion",
        "created": int(completion.started_at.timestamp()),
        "model": completion.alias,
        "choices": [{"index": 0, "message": message, "finish_reason": _openai_finish_reason(completion)}],
        "usage": _usage(completion),
    }


def _chunk_json(
    request_id: str,
    created: int,
    alias: str,
    delta: Optional[Dict[str, Any]],
    finish_reason: Optional[str] = None,
    usage: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """One `chat.completion.chunk`; `delta=None` is the usage-only chunk with
    no choices that `stream_options.include_usage` asks for."""
    return {
        "id": f"chatcmpl-{request_id}",
        "object": "chat.completion.chunk",
        "created": created,
        "model": alias,
        "choices": [] if delta is None else [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
        "usage": usage,
    }


def _sse_data(payload: Dict[str, Any]) -> bytes:
    return f"data: {json.dumps(payload)}\n\n".encode("utf-8")


class _EventStream:
    """An SSE response opened on its first write, so that everything the
    gateway refuses before the first byte — an alias outside the lists, a
    spent quota, a busy card — is still an HTTP status, and only a failure
    after the first byte has to be said inside the stream.

    A write into a connection that is gone never raises. It runs inside the
    provider's stream, or in the frame handler on the peer route, and there
    `ClientConnectionResetError`, an `OSError`, reads as the engine's failure
    and is retried (ADR-041 D4, amendment 2026-11-04). It cancels the handler
    instead, the same thing `handler_cancellation` does when `connection_lost`
    arrives a loop turn later: the call ends and its holds are let go."""

    def __init__(self, request: web.Request):
        self._request = request
        self.response: Optional[web.StreamResponse] = None
        self._handler = asyncio.current_task()
        self._client_left = False

    @property
    def opened(self) -> bool:
        return self.response is not None

    async def _open(self) -> web.StreamResponse:
        if self.response is None:
            self.response = web.StreamResponse(
                status=200, headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"},
            )
            await self.response.prepare(self._request)
        return self.response

    def _the_client_left(self) -> None:
        self._client_left = True
        self._handler.cancel()

    async def write(self, data: bytes) -> None:
        if self._client_left:
            return
        try:
            await (await self._open()).write(data)
        except ConnectionError:
            self._the_client_left()

    async def close(self) -> web.StreamResponse:
        try:
            await (await self._open()).write_eof()
        except ConnectionError:
            self._the_client_left()
        return self.response


# The whole scale this node knows, said in one place because every refusal
# that lists it must list the same words. It is the ladder of an alias whose
# model named none of its own; where one did, its words are the ladder.
KNOWN_EFFORTS = (REASONING_OFF,) + REASONING_EFFORTS

# What the Messages form calls the field, carried into the door so a refusal
# names the field the client wrote rather than the OpenAI form's.
ANTHROPIC_EFFORT_FIELD = "output_config.effort"


def _effort_word(value: Any, *, what: str) -> str:
    """The word as the client wrote it, refused here only when it is not a word.

    Which words are served is the *alias's* question and this layer has not
    resolved one yet: `xhigh` is a rung of its own on a model whose template
    named it and a synonym for `high` on the shared scale, so folding it here
    refused the top rung of the ladder that has it (live, 2026-09-14), and
    listed the shared scale at a door that would have listed the model's words
    one line later. Nothing is folded and nothing is refused for its meaning
    here; `_effort_the_alias_knows` is the one check, against the one list the
    alias asked for actually has.
    """
    if not isinstance(value, str) or not value.strip():
        raise GatewayError(400, f"'{what}' must be a non-empty string", "invalid_value")
    return value.strip()


def _effort_the_alias_knows(
    word: Optional[str], words: Optional[List[str]], *, serves: str, what: str,
) -> Optional[str]:
    """The rung `word` names on one alias, or a 400 listing that alias's words.

    One check per alias and one list in its refusal. Where the alias's model
    named its own words those are the vocabulary — matched as written, never
    folded onto the shared scale first, because a fold is what made `xhigh`
    unreachable on the model that named it — and the word travels on unchanged.
    Where it named none the shared scale is the ladder, and `xhigh` reads as
    `high` there as it always has. `off` is the foot of every ladder and is
    never checked against the rungs: it is not an amount of thinking, and each
    provider has its own way of saying no.
    """
    if word is None:
        return None
    asked = word.strip().lower()
    if words is not None and not words:
        # An empty vocabulary is the alias saying it serves no effort at all, so
        # `off` is refused here too: a provider with no effort channel has no
        # way of saying no either, and answering `off` would promise a knob
        # nobody turns.
        raise GatewayError(
            400,
            f"'{what}' is {word!r}: {serves} serves no reasoning effort at all — its provider "
            "sends none to its engine — so no word reaches it; send the request without an "
            "effort, or to an alias whose provider takes one",
            "invalid_value",
        )
    if asked == REASONING_OFF:
        return REASONING_OFF
    if words:
        for known in words:
            if isinstance(known, str) and known.strip().lower() == asked:
                return known
        raise GatewayError(
            400,
            f"'{what}' is {word!r}: {serves} serves the efforts {', '.join(str(w) for w in words)} — "
            "the words its own model named — and reaches none of them; ask for one of those, or send "
            "the request without an effort",
            "invalid_value",
        )
    folded = normalize_reasoning_effort(word)
    if folded is None:
        raise GatewayError(
            400,
            f"'{what}' is {word!r}, which {serves} does not know; the words it serves are "
            f"{', '.join(KNOWN_EFFORTS)} (xhigh is read as high)",
            "invalid_value",
        )
    return folded


def _openai_effort(body: Dict[str, Any]) -> Optional[str]:
    """`reasoning_effort` as the client wrote it, or None when the request named
    none — which asks for the alias's own default. Which words the alias serves
    is settled where the alias is, one layer down."""
    value = body.get("reasoning_effort")
    if value is None:
        return None
    return _effort_word(value, what="reasoning_effort")


def _anthropic_effort(body: Dict[str, Any]) -> Optional[str]:
    """The Messages form's two ways of asking, as one word or None.

    `output_config.effort` is the word (platform.claude.com/docs/en/api/messages:
    low, medium, high, xhigh, max), and `thinking: {type: disabled}` is `off`.
    `enabled` and `adaptive` name no depth, so they ask for the alias's own
    default and are read as None — `budget_tokens` is a quantity this node's
    scale cannot express and is not folded into a word. Asking for both a
    disabled `thinking` and an effort is a contradiction the client must
    resolve, not one this door picks a side of.
    """
    thinking = body.get("thinking")
    if thinking is not None:
        if not isinstance(thinking, dict) or thinking.get("type") not in ("enabled", "disabled", "adaptive"):
            raise GatewayError(
                400, "'thinking' must be {type: enabled | disabled | adaptive}", "invalid_request_error",
            )
    config = body.get("output_config")
    if config is not None and not isinstance(config, dict):
        raise GatewayError(400, "'output_config' must be an object", "invalid_request_error")
    asked = (config or {}).get("effort")
    word = None if asked is None else _effort_word(asked, what=ANTHROPIC_EFFORT_FIELD)
    if thinking is not None and thinking["type"] == "disabled":
        if word is not None and word.lower() != REASONING_OFF:
            raise GatewayError(
                400,
                f"'thinking' is disabled and 'output_config.effort' asks for {word!r}: the two contradict "
                "each other, and this node will not choose between them; send one of them",
                "invalid_request_error",
            )
        return REASONING_OFF
    return word


def _image_for_the_door(data: Any, mime_type: Any, *, what: str, max_bytes: int) -> Dict[str, Any]:
    """One image as the two fields DPTP §3.4 requires, or a refusal naming what
    is wrong with it. The cap is the wire's own, checked on the decoded bytes
    before anything is sent anywhere."""
    if not isinstance(mime_type, str) or not mime_type:
        raise GatewayError(400, f"{what} carries no media type", "invalid_request_error")
    if not isinstance(data, str) or not data:
        raise GatewayError(400, f"{what} carries no base64 data", "invalid_request_error")
    try:
        raw = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError) as e:
        raise GatewayError(400, f"{what} is not base64: {e}", "invalid_request_error")
    if exceeds_byte_cap(len(raw), max_bytes):
        raise GatewayError(
            413,
            f"{what} is {len(raw) / (1024 * 1024):.2f} MB, past the "
            f"{max_bytes / (1024 * 1024):.0f} MB this node carries ([vision] max_image_size_mb)",
            "image_too_large",
        )
    return {"base64": data, "mime_type": mime_type}


def _image_from_data_url(url: Any, *, what: str, max_bytes: int) -> Dict[str, Any]:
    """An OpenAI `image_url` as the wire's image dict. Only a `data:` URL: this
    node fetches nothing from the web on a client's behalf, and a link it
    refuses to follow must not look like one it followed."""
    if not isinstance(url, str) or not url:
        raise GatewayError(400, f"{what} carries no 'url'", "invalid_request_error")
    if url.startswith(("http://", "https://")):
        raise GatewayError(
            400,
            f"{what} is a web URL: the gateway fetches nothing from the web, so send the image "
            "as a data:<mime>;base64,<payload> URL",
            "invalid_request_error",
        )
    if not url.startswith("data:") or "," not in url:
        raise GatewayError(
            400, f"{what} is not a data URL; the form is data:<mime>;base64,<payload>", "invalid_request_error",
        )
    header, _, payload = url[len("data:"):].partition(",")
    if not header.endswith(";base64"):
        raise GatewayError(
            400, f"{what} is a data URL that is not base64-encoded; the form is data:<mime>;base64,<payload>",
            "invalid_request_error",
        )
    return _image_for_the_door(payload, header[: -len(";base64")], what=what, max_bytes=max_bytes)


def _image_from_anthropic_source(source: Any, *, what: str, max_bytes: int) -> Dict[str, Any]:
    """An Anthropic `image` block's source as the wire's image dict. `url` and
    `file` are refused for the same reason a web URL is on the other form."""
    if not isinstance(source, dict):
        raise GatewayError(400, f"{what} has no 'source' object", "invalid_request_error")
    kind = source.get("type")
    if kind == "url":
        raise GatewayError(
            400,
            f"{what} has a url source: the gateway fetches nothing from the web, so send the image "
            "as {type: base64, media_type, data}",
            "invalid_request_error",
        )
    if kind != "base64":
        raise GatewayError(
            400,
            f"{what} has a source of type {kind!r}; only {{type: base64, media_type, data}} crosses "
            "the gateway",
            "invalid_request_error",
        )
    return _image_for_the_door(source.get("data"), source.get("media_type"), what=what, max_bytes=max_bytes)


def _text_of(content: Any, *, what: str, images: Optional[List[Dict[str, Any]]] = None,
             max_image_bytes: int = 0) -> str:
    """The text of an OpenAI `content`: a string, `null`, or an array of parts.

    `text` parts make the text. An `image_url` part is checked and appended to
    `images`, the flat list the vision entry point and the peer wire carry
    beside the prompt; the user turn it stood in is rebuilt around it by
    `_openai_user_blocks`. Where `images` is None no image may stand — a system
    turn and a tool result have nowhere to put one — and the refusal says so.
    Every other part type is refused by name.
    """
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        raise GatewayError(400, f"{what} 'content' must be a string, null or an array of parts", "invalid_request_error")
    parts: List[str] = []
    for position, part in enumerate(content):
        if not isinstance(part, dict):
            raise GatewayError(400, f"{what} 'content' parts must be objects", "invalid_request_error")
        kind = part.get("type")
        if kind == "text":
            parts.append(str(part.get("text") or ""))
        elif kind == "image_url":
            if images is None:
                raise GatewayError(
                    400, f"{what} 'content' carries an image; an image crosses the gateway in a user turn only",
                    "invalid_request_error",
                )
            url = (part.get("image_url") or {}).get("url") if isinstance(part.get("image_url"), dict) else None
            images.append(_image_from_data_url(
                url, what=f"{what} content[{position}]", max_bytes=max_image_bytes,
            ))
        else:
            raise GatewayError(
                400,
                f"{what} 'content' carries a part of type {kind!r}; only 'text' and 'image_url' parts "
                "cross the gateway",
                "invalid_request_error",
            )
    return "\n\n".join(p for p in parts if p)


def _openai_user_blocks(content: List[Dict[str, Any]], images: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """A user turn's parts, already checked by `_text_of`, as Anthropic blocks
    in the order they were written: each text part a `text` block, each
    `image_url` part the `image` block the providers' converter reads, built
    from the checked image `_text_of` appended for it. `images` is those
    images, one per `image_url` part, in order. An empty text part is left out:
    it says nothing, and a text block with nothing in it is refused by some
    wires."""
    blocks: List[Dict[str, Any]] = []
    pictures = iter(images)
    for part in content:
        if part.get("type") == "image_url":
            image = next(pictures)
            blocks.append({"type": "image", "source": {
                "type": "base64", "media_type": image["mime_type"], "data": image["base64"],
            }})
        elif part.get("text"):
            blocks.append({"type": "text", "text": str(part["text"])})
    return blocks


def _turns_without_images(turns: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The turns with every top-level `image` block taken out: what the text
    renderer and the peer wire were given before images stayed in their turns.

    A turn that loses an image and keeps exactly one block, or keeps any block
    that is not text, keeps what is left as the client wrote it. A turn left
    with no block or with several text blocks becomes one text block, the
    non-empty texts joined as `_text_of` joins an OpenAI turn's parts. On the
    OpenAI form that is the very turn the parser built before; on the Messages
    form it differs in two cases only — a turn that was nothing but images is
    one empty text block rather than no block, which renders the same, and
    several text blocks beside an image are separated where the renderer used
    to glue them into one word. An image a tool returned inside its `tool_result` is
    not top-level and is not touched, as before.
    """
    out: List[Dict[str, Any]] = []
    for turn in turns:
        content = turn.get("content")
        if not isinstance(content, list) or not any(
            isinstance(block, dict) and block.get("type") == "image" for block in content
        ):
            out.append(turn)
            continue
        kept = [block for block in content if not (isinstance(block, dict) and block.get("type") == "image")]
        if len(kept) != 1 and all(isinstance(block, dict) and block.get("type") == "text" for block in kept):
            kept = [{"type": "text", "text": "\n\n".join(block.get("text") or "" for block in kept
                                                         if block.get("text"))}]
        out.append(dict(turn, content=kept))
    return out


def _tool_use_from_openai(call: Any, position: int) -> Dict[str, Any]:
    """An OpenAI `tool_calls` entry as the `tool_use` block inside. The
    arguments string must parse: one that does not is the client's error,
    said so, rather than an empty input handed to the model."""
    function = call.get("function") if isinstance(call, dict) else None
    if not isinstance(function, dict) or not isinstance(function.get("name"), str) or not function["name"]:
        raise GatewayError(
            400, f"tool_calls[{position}] must be {{id, type: 'function', function: {{name, arguments}}}}",
            "invalid_request_error",
        )
    arguments = function.get("arguments")
    if arguments in (None, ""):
        input_data: Any = {}
    elif isinstance(arguments, str):
        try:
            input_data = json.loads(arguments)
        except json.JSONDecodeError as e:
            raise GatewayError(400, f"tool_calls[{position}].function.arguments is not JSON: {e}", "invalid_request_error")
    elif isinstance(arguments, dict):
        input_data = arguments  # some clients send the object itself; read, not refused
    else:
        raise GatewayError(400, f"tool_calls[{position}].function.arguments must be a JSON string", "invalid_request_error")
    if not isinstance(input_data, dict):
        raise GatewayError(400, f"tool_calls[{position}].function.arguments must encode a JSON object", "invalid_request_error")
    return {"type": "tool_use", "id": call.get("id") or f"call_{position}", "name": function["name"], "input": input_data}


def _openai_messages(messages: Any, *, max_image_bytes: int = 0
                     ) -> Tuple[str, List[Dict[str, Any]], List[Dict[str, Any]]]:
    """The request's `messages` as `(system, turns, images)` in the Anthropic
    shape the door takes, or a 400 saying what is wrong with them. An image
    is in both: an `image` block at its place in its user turn, and the wire's
    image dict on the flat `images` list.

    Mirrors `DpcLlmAdapter._convert_messages_to_anthropic`, the in-house
    consumer of the same shapes: `system` and `developer` turns become the
    system part, an assistant turn's `tool_calls` become `tool_use` blocks,
    and a run of `tool` turns becomes one user turn of `tool_result` blocks —
    the providers' converters take them from there. What differs is that a
    malformed turn is a 400 here rather than a silent default.
    """
    if not isinstance(messages, list) or not messages:
        raise GatewayError(400, "'messages' must be a non-empty array", "invalid_request_error")
    system_parts: List[str] = []
    turns: List[Dict[str, Any]] = []
    images: List[Dict[str, Any]] = []
    for position, message in enumerate(messages):
        if not isinstance(message, dict):
            raise GatewayError(400, "each message must be an object with 'role' and 'content'", "invalid_request_error")
        role = message.get("role")
        what = f"messages[{position}]"
        if role in ("system", "developer"):
            # OpenAI's newer name for the system turn; the door knows one word for it.
            system_parts.append(_text_of(message.get("content"), what=what))
        elif role == "user":
            content = message.get("content")
            if isinstance(content, str):
                turns.append({"role": "user", "content": content})
            else:
                before = len(images)
                text = _text_of(content, what=what, images=images, max_image_bytes=max_image_bytes)
                if len(images) == before:
                    turns.append({"role": "user", "content": [{"type": "text", "text": text}]})
                else:
                    # The image stays in its turn as well as on the flat list: the
                    # tools path hands the turns to a provider that sees them there.
                    turns.append({"role": "user", "content": _openai_user_blocks(content, images[before:])})
        elif role == "assistant":
            if "function_call" in message:
                raise GatewayError(
                    400, f"{what} carries the legacy 'function_call' field; send 'tool_calls'", "invalid_request_error",
                )
            blocks: List[Dict[str, Any]] = []
            text = _text_of(message.get("content"), what=what)
            if text:
                blocks.append({"type": "text", "text": text})
            tool_calls = message.get("tool_calls") or []
            if not isinstance(tool_calls, list):
                raise GatewayError(400, f"{what} 'tool_calls' must be an array", "invalid_request_error")
            blocks.extend(_tool_use_from_openai(call, index) for index, call in enumerate(tool_calls))
            turns.append({"role": "assistant", "content": blocks or [{"type": "text", "text": ""}]})
        elif role == "tool":
            tool_call_id = message.get("tool_call_id")
            if not isinstance(tool_call_id, str) or not tool_call_id:
                raise GatewayError(400, f"{what} is a tool turn without 'tool_call_id'", "invalid_request_error")
            block = {"type": "tool_result", "tool_use_id": tool_call_id,
                     "content": _text_of(message.get("content"), what=what)}
            previous = turns[-1] if turns else None
            if (previous is not None and previous["role"] == "user" and isinstance(previous["content"], list)
                    and all(b.get("type") == "tool_result" for b in previous["content"])):
                previous["content"].append(block)
            else:
                turns.append({"role": "user", "content": [block]})
        else:
            raise GatewayError(
                400, f"{what} has role {role!r}; the roles are system, developer, user, assistant and tool",
                "invalid_request_error",
            )
    return "\n\n".join(p for p in system_parts if p), turns, images


# What no provider on this node can do with a tool field, said once for both shapes.
_CANNOT_FORCE = ("cannot be honoured: every native tool path on this node asks its model with "
                 "tool_choice auto, so a call cannot be forced; send auto and name the tool in the prompt")
_CANNOT_LIMIT_PARALLEL = ("cannot be honoured: the providers on this node decide how many calls a turn "
                          "makes; omit it")


def _openai_tools(body: Dict[str, Any]) -> Optional[List[Dict[str, Any]]]:
    """The request's `tools` in the Anthropic shape the door takes, or None
    when there are none or `tool_choice` is `none` — honoured by omission,
    which is what `none` means. A tool field this node cannot honour is a
    400 naming it, never dropped."""
    if "functions" in body or "function_call" in body:
        raise GatewayError(
            400, "the legacy 'functions' / 'function_call' fields are not served; send 'tools' and 'tool_choice'",
            "invalid_request_error",
        )
    tools = body.get("tools")
    if tools is None:
        tools = []
    if not isinstance(tools, list):
        raise GatewayError(400, "'tools' must be an array", "invalid_request_error")
    for position, tool in enumerate(tools):
        function = tool.get("function") if isinstance(tool, dict) else None
        if (not isinstance(tool, dict) or tool.get("type", "function") != "function"
                or not isinstance(function, dict) or not isinstance(function.get("name"), str) or not function["name"]):
            raise GatewayError(
                400, f"tools[{position}] must be {{type: 'function', function: {{name, description, parameters}}}}",
                "invalid_request_error",
            )
    choice = body.get("tool_choice")
    if choice is None or choice == "auto":
        pass
    elif choice == "none":
        tools = []
    elif choice == "required" or isinstance(choice, dict):
        raise GatewayError(400, f"tool_choice {json.dumps(choice)} {_CANNOT_FORCE}", "invalid_request_error")
    else:
        raise GatewayError(400, "'tool_choice' must be 'auto', 'none', 'required' or an object", "invalid_request_error")
    if body.get("parallel_tool_calls") is False:
        raise GatewayError(400, f"parallel_tool_calls: false {_CANNOT_LIMIT_PARALLEL}", "invalid_request_error")
    if not tools:
        return None
    return DpcLlmAdapter._convert_tools_to_anthropic(tools)


async def _json_body(request: web.Request) -> Dict[str, Any]:
    try:
        body = await request.json()
    except Exception:
        raise GatewayError(400, "the request body is not JSON", "invalid_request_error")
    if not isinstance(body, dict):
        raise GatewayError(400, "the request body must be a JSON object", "invalid_request_error")
    return body


def _alias_of(body: Dict[str, Any]) -> str:
    alias = body.get("model")
    if not isinstance(alias, str) or not alias:
        raise GatewayError(400, "'model' must name a provider alias this node serves", "invalid_request_error")
    return alias


def local_engine_state(provider: Any) -> Optional[str]:
    """The state of the engine this node runs behind `provider`; None where it runs none."""
    supervisor = getattr(provider, "supervisor", None)
    return engine_state(supervisor) if isinstance(supervisor, LlamaServerSupervisor) else None


def _engine_state_extras(state: Any, seen_at: Optional[str]) -> Dict[str, Any]:
    """`engine_state` and `engine_state_at`, when this node read it or was told it. Both are
    absent where nothing is known: a vendor's model, an older host, a word DPTP §3.5 does not
    define."""
    if state not in ENGINE_STATES:
        return {}
    return {"engine_state": state, **({"engine_state_at": seen_at} if seen_at else {})}


def _peer_row_extras(row: Dict[str, Any], seen_at: Optional[str] = None) -> Dict[str, Any]:
    """A host's `tariff`, `settings`, `context_window` and `engine_state` carried onto its row.

    Copied, never recomputed: on a `remote:` row these are the host's own
    statements about its own alias (DPTP §3.5), and an OpenAI client ignores
    the keys it does not know. `context_window` is what one conversation may
    occupy — not `n_ctx`, the pool every slot shares, which does not derive
    from it (`window_outgrows_pool`) — read by `stated_context_window`, the one
    reader the menu entry uses too. A host that does not know states None, and
    the key is then absent rather than guessed.
    """
    extras = {key: row[key] for key in ("tariff", "settings") if isinstance(row.get(key), dict)}
    window = stated_context_window(row)
    if window is not None:
        extras["context_window"] = window
    return {**extras, **_engine_state_extras(row.get("engine_state"), seen_at)}


def _request_remote(request: web.Request) -> str:
    peername = getattr(getattr(request, "transport", None), "get_extra_info", lambda _k: None)("peername")
    if isinstance(peername, (tuple, list)) and len(peername) >= 2:
        return f"{peername[0]}:{peername[1]}"
    return str(getattr(request, "remote", None) or "unknown")


def _record_gateway_http_refusal(
    request: web.Request,
    status: int,
    code: str,
    *,
    request_id: Optional[str] = None,
    action_ledger: Optional[ActionLedger] = None,
) -> None:
    remote = _request_remote(request)
    ua = " ".join(str(request.headers.get("User-Agent") or "").split())[:120]
    if status in (400, 401, 403):
        outcome = "denied"
    elif status == 429:
        outcome = "rate_limited"
    else:
        outcome = "error"
    meta: Dict[str, Any] = {"status_code": status, "remote": remote}
    if ua:
        meta["user_agent"] = ua
    row = (action_ledger or default_action_ledger()).record(
        who=f"http:{remote}",
        surface="http_gateway",
        action=f"{request.method} {request.path}",
        target=request.path,
        correlation_id=request_id,
        outcome=outcome,
        reason=f"{status} {code}",
        meta=meta,
    )
    if row is not None:
        logger.log(logging.ERROR if status >= 500 else logging.WARNING, "%s", format_action_line(row))


def _log_refusal(request: web.Request, e: GatewayError, request_id: Optional[str] = None) -> None:
    """One line per refusal, so the next one is diagnosable from this machine.

    A refusal reaches the client and left nothing here; the line carries what
    tells one apart — status, code, path and the sentence `GatewayError`
    already words — and never the key, the prompt, a message or the system
    prompt, because this is a diagnostic line and not a transcript.
    """
    remote = _request_remote(request)
    logger.log(
        logging.ERROR if e.status >= 500 else logging.WARNING,
        "gateway refused %s %s: %s %s: %s%s [remote=%s]",
        request.method, request.path, e.status, e.code or "no_code", e.message,
        f" [request_id={request_id}]" if request_id else "",
        remote,
    )
    if 400 <= e.status <= 403 or e.status == 429:
        _record_gateway_http_refusal(request, e.status, e.code or "no_code", request_id=request_id)


class GatewayServer:
    """The OpenAI- and Anthropic-compatible HTTP surface over one `Gateway`."""

    def __init__(
        self,
        core_service: "CoreService",
        host: str = GATEWAY_HOST,
        port: int = 9997,
        *,
        key_path: Optional[Path] = None,
        ledger: Optional[NodeLedger] = None,
        inference_lock: Optional[asyncio.Semaphore] = None,
    ):
        if host != GATEWAY_HOST:
            raise GatewayConfigError(
                f"[gateway] host is {host!r}; the gateway listens on {GATEWAY_HOST} only and the "
                "value is not configurable (ADR-041 D1)"
            )
        from dpc_protocol.paths import dpc_home
        self.host = host
        self.port = port
        self.key_path = Path(key_path) if key_path is not None else dpc_home() / GATEWAY_KEY_NAME
        self.gateway = Gateway(core_service, ledger=ledger, inference_lock=inference_lock)
        self._key = ""
        self._runner: Optional[web.AppRunner] = None
        self._site: Optional[web.TCPSite] = None

    @property
    def is_running(self) -> bool:
        return self._site is not None

    def bound_address(self) -> Tuple[str, int]:
        """The address the socket actually holds — port 0 resolves here."""
        if self._runner is None or not self._runner.addresses:
            raise RuntimeError("the gateway is not listening")
        address = self._runner.addresses[0]
        return str(address[0]), int(address[1])

    def _load_or_create_key(self) -> str:
        """Read the key, or write one if there is none.

        Read first is the whole rule: a key that exists is never replaced, so
        an IDE configured with it keeps working across restarts. Written the
        way `local_api._generate_and_persist_auth_token` writes `.ws_token`,
        including the mode call that is advisory on Windows.
        """
        try:
            key = self.key_path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            key = ""
        if key:
            from .secret_redaction import register_runtime_secret
            register_runtime_secret(key)
            return key
        key = new_gateway_key()
        write_gateway_key(self.key_path, key)
        from .secret_redaction import register_runtime_secret
        register_runtime_secret(key)
        logger.info(
            "Gateway key written to %s; rotate it with the rotate_gateway_key command",
            self.key_path,
        )
        return key

    def rotate_key(self) -> str:
        """A new key on disk, then in the running listener: `_guard` compares
        every request against `self._key`, so the old one is 401 on the next
        request with no restart. Returned once, in clear, to be pasted."""
        key = rotate_gateway_key(self.key_path)
        self._key = key
        from .secret_redaction import register_runtime_secret
        register_runtime_secret(key)
        return key

    @property
    def key_masked(self) -> Optional[str]:
        """The running key masked, or the file's when the listener is down."""
        key = self._key
        if not key:
            try:
                key = self.key_path.read_text(encoding="utf-8").strip()
            except OSError:
                key = ""
        return mask_gateway_key(key)

    async def start(self) -> None:
        # Refused before the port opens: a bad list is a named error at start,
        # not a 503 discovered by the first client (ADR-041 D5, D7).
        self.gateway.serving_lists()
        self._key = self._load_or_create_key()

        # aiohttp's own default body cap is 1 MiB, which would refuse most of
        # the images this door now carries before any handler saw them. Four
        # times the image cap leaves room for base64's extra third and for the
        # conversation beside it; the image itself is still bounded by
        # `[vision] max_image_size_mb`, checked on the decoded bytes.
        app = web.Application(
            middlewares=[self._guard], client_max_size=4 * self.gateway.max_image_bytes(),
        )
        # One models list for both shapes: Claude Code does not need a models route.
        app.router.add_get("/v1/models", self._models)
        app.router.add_post("/v1/chat/completions", self._chat_completions)
        app.router.add_post(MESSAGES_PATH, self._messages)
        # Any method, so a client that asks the wrong way still reads the
        # sentence rather than a 405 that says nothing about this door.
        for path in UNSERVED_ROUTES:
            app.router.add_route("*", path, self._unserved)
        # `handler_cancellation`: a client's connection closing cancels its
        # handler, so a generation nobody will read stops where it stands, in the
        # reasoning or inside a call that writes only at its end (ADR-041 D4,
        # amendment 2026-11-04). Off by default in aiohttp.
        runner = web.AppRunner(app, access_log=None, handler_cancellation=True)
        await runner.setup()
        site = web.TCPSite(runner, self.host, self.port)
        try:
            await site.start()
        except BaseException:
            await runner.cleanup()
            raise
        self._runner, self._site = runner, site
        self.port = self.bound_address()[1]
        logger.info(
            "Gateway listening on http://%s:%d (OpenAI /v1/chat/completions and Anthropic /v1/messages)",
            self.host, self.port,
        )

    async def stop(self) -> None:
        runner, self._runner, self._site = self._runner, None, None
        if runner is not None:
            await runner.cleanup()
            logger.info("OpenAI- and Anthropic-compatible gateway stopped")

    def _accepted_hosts(self) -> Tuple[str, ...]:
        return tuple(f"{name}:{self.port}" for name in HOST_NAMES)

    @staticmethod
    def _presented_key(request: web.Request) -> str:
        """The key as either shape's clients send it: `x-api-key: <key>` (the
        Anthropic SDKs, Claude Code with ANTHROPIC_API_KEY) or
        `Authorization: Bearer <key>` (OpenAI clients, Claude Code with
        ANTHROPIC_AUTH_TOKEN). Both forms open every route; `anthropic-version`
        and `anthropic-beta` are read by nobody."""
        presented = request.headers.get("x-api-key", "")
        if presented:
            return presented
        authorization = request.headers.get("Authorization", "")
        return authorization[len("Bearer "):] if authorization.startswith("Bearer ") else ""

    @web.middleware
    async def _guard(self, request: web.Request, handler):
        """Host, then the key, then the handler; a `GatewayError` becomes its status.

        The envelope is chosen by path: under `/v1/messages` a refusal is the
        Anthropic error object, elsewhere the OpenAI one, so a client of
        either shape parses what it expects even when no handler ran.
        """
        error = _anthropic_error if request.path.startswith(ANTHROPIC_PATHS) else _error
        host = request.headers.get("Host", "")
        if host not in self._accepted_hosts():
            _record_gateway_http_refusal(request, 400, "invalid_host")
            accepted = " or ".join(self._accepted_hosts())
            return error(400, f"Host {host!r} is not this gateway: it answers to {accepted} only", "invalid_host")
        presented = self._presented_key(request)
        if not presented or not secrets.compare_digest(presented, self._key):
            _record_gateway_http_refusal(request, 401, "invalid_api_key")
            return error(
                401,
                "no gateway key, or the wrong one: send 'x-api-key: <key>' or 'Authorization: Bearer <key>' "
                f"with the contents of {self.key_path.name} in the DPC home directory",
                "invalid_api_key",
            )
        try:
            return await handler(request)
        except asyncio.CancelledError:
            # The client's connection closed, or this listener is stopping.
            logger.info("gateway %s %s ended before its answer: the client left or the listener "
                        "is stopping, and the call ended with it", request.method, request.path)
            raise
        except GatewayError as e:
            _log_refusal(request, e)
            return error(e.status, e.message, e.code, e.retry_after_sec)
        except GatewayConfigError as e:
            # Its own arm because it is a `ValueError` and not a `GatewayError`,
            # and through the same helper so it leaves the same line.
            refused = GatewayError(503, f"the gateway's serving lists are refused: {e}", "serving_lists_refused")
            _log_refusal(request, refused)
            return error(refused.status, refused.message, refused.code)

    async def _unserved(self, request: web.Request) -> web.Response:
        """A route this door does not serve, refused by name.

        Behind the key like every other route: the door says what it is before
        it says what it serves. The sentence is the one `UNSERVED_ROUTES` holds
        for this path, and the guard wears it in whichever envelope the path
        belongs to.
        """
        raise GatewayError(404, UNSERVED_ROUTES[request.path], "endpoint_not_served")

    async def _models(self, request: web.Request) -> web.Response:
        """The chat models this door serves, on both halves of the menu.

        Chat models and no others: a transcription-only alias is left off, on
        this node's serving lists and on a peer's rows alike, because a client
        reads this list as the menu it may complete against and a row it cannot
        call is a refusal moved from the door to after the choice.

        The membership rule is `Gateway.chat_menu`'s — this node's own while
        both switches are on, then each proved peer's, whatever this node's
        own flag says, since the door those rows stand in is the peer's. What
        this route adds is the OpenAI envelope: `owned_by`, and what each half of
        the menu states of a model: `tariff`, `settings`, `context_window` and the
        state of its engine, so a client need not spend a prompt to learn that a
        model is still loading.
        """
        data = [
            {"id": entry.id, "object": "model", "created": 0,
             "owned_by": entry.peer_id or entry.owner,
             **(_peer_row_extras(entry.row, self.gateway.peer_menu_at(entry.peer_id))
                if entry.row is not None
                else self.gateway.local_row_extras(entry.alias))}
            for entry in self.gateway.chat_menu()
        ]
        return web.json_response({"object": "list", "data": data})

    async def _chat_completions(self, request: web.Request) -> web.StreamResponse:
        body = await _json_body(request)
        alias = _alias_of(body)
        system, messages, images = _openai_messages(
            body.get("messages"), max_image_bytes=self.gateway.max_image_bytes(),
        )
        tools = _openai_tools(body)
        effort = _openai_effort(body)
        # The flattened turns both routes carry: what an older host reads on
        # the peer wire, and the emptiness test below. Rendered from the turns
        # the peer wire carries, so the prompt and the turns beside it agree.
        prompt = flatten_messages(_turns_without_images(messages), system)
        if not prompt and not images:
            raise GatewayError(400, "no message carries text", "invalid_request_error")
        # Sampling parameters (temperature, max_tokens, ...) are the alias's own
        # configuration on this node and are not read from the request.
        if body.get("stream"):
            options = body.get("stream_options") if isinstance(body.get("stream_options"), dict) else {}
            return await self._stream(request, alias, prompt, messages, system, tools,
                                      images=images, reasoning_effort=effort,
                                      include_usage=bool(options.get("include_usage")))
        completion = await self.gateway.complete(alias, prompt, messages=messages, system=system, tools=tools,
                                                 images=images, reasoning_effort=effort)
        return web.json_response(_chat_completion_json(completion))

    async def _stream(
        self,
        request: web.Request,
        alias: str,
        prompt: str,
        messages: List[Dict[str, Any]],
        system: Any,
        tools: Optional[List[Dict[str, Any]]],
        *,
        images: Optional[List[Dict[str, Any]]] = None,
        reasoning_effort: Optional[str] = None,
        include_usage: bool,
    ) -> web.StreamResponse:
        """One `chat.completion.chunk` per chunk the door hands back, then the
        calls, the stop word and the usage, then `[DONE]`. Where no chunk came
        before the answer — an image, or a host that sends none — the text and
        the stop word share one chunk, as this route wrote before; a call is
        one chunk, since the door hands it back parsed. Every event carries the
        id minted here, which is also the id the call runs under on either
        route — the shape's contract is one id per response, and the ledger
        rows of both nodes join the client on it.

        Reasoning travels as `reasoning_content` deltas, the field DeepSeek,
        llama-server and the Strata launcher stream: as the provider makes it on
        a provider's stream, in one delta in front of the text on a path that
        answers whole. Raw, on purpose (ADR-041 D4, amendment 2026-11-04). Only
        a peer that sent chunks puts it behind the text, because the reasoning
        rides the frame that ends them."""
        request_id = str(uuid.uuid4())
        created = int(time.time())
        stream = _EventStream(request)
        wrote_role = False
        wrote_text = False
        wrote_reasoning = False

        async def emit(delta: Optional[Dict[str, Any]], finish_reason: Optional[str] = None,
                       usage: Optional[Dict[str, Any]] = None) -> None:
            await stream.write(_sse_data(_chunk_json(request_id, created, alias, delta, finish_reason, usage)))

        def with_role_once(delta: Dict[str, Any]) -> Dict[str, Any]:
            nonlocal wrote_role
            if wrote_role:
                return delta
            wrote_role = True
            return {"role": "assistant", **delta}

        async def on_chunk(text: str, _conversation_id: Any = None) -> None:
            nonlocal wrote_text
            if not text:
                return
            wrote_text = True
            await emit(with_role_once({"content": text}))

        async def on_reasoning(text: str, _conversation_id: Any = None) -> None:
            nonlocal wrote_reasoning
            wrote_reasoning = True
            await emit(with_role_once({"reasoning_content": text}))

        try:
            completion = await self.gateway.complete(
                alias, prompt, messages=messages, system=system, tools=tools, on_chunk=on_chunk,
                on_reasoning=on_reasoning,
                images=images, reasoning_effort=reasoning_effort, request_id=request_id,
            )
        except GatewayError as e:
            if not stream.opened:
                raise
            _log_refusal(request, e, request_id)
            # OpenAI has no error event; its clients surface an `error` object on a data line.
            await stream.write(_sse_data({"error": {
                "message": e.message, "type": _ERROR_TYPES.get(e.status, "server_error"), "code": e.code or None,
                "retry_after_sec": e.retry_after_sec,
            }}))
            await stream.write(b"data: [DONE]\n\n")
            return await stream.close()

        # Whatever no callback carried. On the local route text already written with
        # no reasoning delta means the reasoning was in that text, as `<think>` tags.
        if completion.thinking and not wrote_reasoning and (not wrote_text or completion.route == "peer"):
            await emit(with_role_once({"reasoning_content": completion.thinking}))
        finish_reason = _openai_finish_reason(completion)
        inline_usage = None if include_usage else _usage(completion)
        finished = False
        if wrote_text and completion.cut_note:
            # `completion.text` ends in the note, and the client has the rest of it already.
            await emit(with_role_once({"content": f"\n\n{completion.cut_note}"}))
        if not wrote_text and completion.text:
            if completion.tool_calls:
                await emit(with_role_once({"content": completion.text}))
            else:
                await emit(with_role_once({"content": completion.text}), finish_reason, inline_usage)
                finished = True
            wrote_text = True
        if completion.tool_calls:
            calls = [dict(call, index=index) for index, call in enumerate(_openai_tool_calls(completion))]
            await emit(with_role_once({"tool_calls": calls}))
        if not finished:
            await emit({}, finish_reason, inline_usage)
        if include_usage:
            await emit(None, None, _usage(completion))
        await stream.write(b"data: [DONE]\n\n")
        return await stream.close()

    async def _messages(self, request: web.Request) -> web.StreamResponse:
        body = await _json_body(request)
        alias = _alias_of(body)
        system, messages, images = _anthropic_request(
            body, max_image_bytes=self.gateway.max_image_bytes(), path=request.path,
        )
        tools = _anthropic_tools(body)
        effort = _anthropic_effort(body)
        # The flattened turns both routes carry: what an older host reads on
        # the peer wire, and the emptiness test below. Rendered from the turns
        # the peer wire carries, so the prompt and the turns beside it agree.
        prompt = flatten_messages(_turns_without_images(messages), system)
        if not prompt and not images:
            raise GatewayError(400, "no message carries text", "invalid_request_error")
        # `max_tokens` is required by the Messages API and read by nobody here:
        # sampling (max_tokens, temperature, top_p, stop_sequences) is the
        # alias's own configuration on this node, as on the OpenAI route —
        # `thinking` excepted, whose `type` is now read as an effort word.
        if body.get("stream"):
            return await self._stream_messages(request, alias, prompt, messages, system, tools,
                                               images=images, reasoning_effort=effort)
        completion = await self.gateway.complete(alias, prompt, messages=messages, system=system, tools=tools,
                                                 images=images, reasoning_effort=effort,
                                                 effort_field=ANTHROPIC_EFFORT_FIELD)
        return web.json_response(_message_json(completion))

    async def _stream_messages(
        self,
        request: web.Request,
        alias: str,
        prompt: str,
        messages: List[Dict[str, Any]],
        system: Any,
        tools: Optional[List[Dict[str, Any]]],
        *,
        images: Optional[List[Dict[str, Any]]] = None,
        reasoning_effort: Optional[str] = None,
    ) -> web.StreamResponse:
        """`message_start`, a text block fed by the door's chunks, one `tool_use`
        block per call with its whole input in one `input_json_delta` (the door
        hands the call back parsed), `message_delta` with the counts, `message_stop`.
        A head written before the door has counted says `input_tokens: 0`; the
        cumulative usage on `message_delta` carries the count. `message_start`
        carries the id minted here whether it leaves before the answer or after
        it, and that is the id the call runs under.

        Thinking is not handed over on this form, as text or as a block: a real
        block carries a signature this door cannot make (ADR-041 D4, amendment
        2026-11-04). Its count travels on `message_delta`."""
        minted = str(uuid.uuid4())
        stream = _EventStream(request)
        text_block_open = False

        async def on_chunk(text: str, _conversation_id: Any = None) -> None:
            nonlocal text_block_open
            if not text:
                return
            if not stream.opened:
                await stream.write(_sse_event(_message_head(minted, alias, input_usage={"input_tokens": 0})))
                await stream.write(_sse_event(_content_block_start(0)))
                text_block_open = True
            await stream.write(_sse_event(_text_delta(0, text)))

        try:
            completion = await self.gateway.complete(
                alias, prompt, messages=messages, system=system, tools=tools, on_chunk=on_chunk,
                images=images, reasoning_effort=reasoning_effort, request_id=minted,
                effort_field=ANTHROPIC_EFFORT_FIELD,
            )
        except GatewayError as e:
            if not stream.opened:
                raise
            _log_refusal(request, e, minted)
            await stream.write(_sse_event({"type": "error", "error": {
                "type": _ANTHROPIC_ERROR_TYPES.get(e.status, "api_error"), "message": e.message,
            }}))
            return await stream.close()

        index = 0
        if not stream.opened:
            await stream.write(_sse_event(
                _message_head(minted, alias, input_usage=_anthropic_input(completion))))
            if completion.text or not completion.tool_calls:
                # A text block even when empty, as the non-stream shape has one.
                await stream.write(_sse_event(_content_block_start(0)))
                await stream.write(_sse_event(_text_delta(0, completion.text)))
                text_block_open = True
        elif text_block_open and completion.cut_note:
            # The block is open with the text the client has; the note goes after it, once.
            await stream.write(_sse_event(_text_delta(0, f"\n\n{completion.cut_note}")))
        if text_block_open:
            await stream.write(_sse_event(_content_block_stop(0)))
            index = 1
        for call in completion.tool_calls:
            await stream.write(_sse_event({
                "type": "content_block_start", "index": index,
                "content_block": {"type": "tool_use", "id": call.get("id"), "name": call.get("name"), "input": {}},
            }))
            await stream.write(_sse_event({
                "type": "content_block_delta", "index": index,
                "delta": {"type": "input_json_delta", "partial_json": json.dumps(call.get("input") or {})},
            }))
            await stream.write(_sse_event(_content_block_stop(index)))
            index += 1
        await stream.write(_sse_event(_message_delta(completion)))
        await stream.write(_sse_event(_message_stop()))
        return await stream.close()


# --- the Anthropic Messages shape ------------------------------------------------


def _anthropic_error(
    status: int, message: str, code: str = "", retry_after_sec: Optional[float] = None,
) -> web.Response:
    """The same refusal `_error` renders, in the Anthropic envelope; `code` is
    accepted so the guard can call either renderer alike, and is not sent —
    the envelope has no field for it. `retry_after_sec` becomes the same
    `Retry-After` header regardless of envelope."""
    body = {"type": "error", "error": {"type": _ANTHROPIC_ERROR_TYPES.get(status, "api_error"), "message": message}}
    headers = {"Retry-After": str(int(retry_after_sec))} if retry_after_sec is not None else None
    return web.json_response(body, status=status, headers=headers)


# The provider's OpenAI word in the Anthropic vocabulary. An unmapped word
# travels as it is rather than being folded into `end_turn`.
_STOP_REASONS = {
    "stop": "end_turn",
    "length": "max_tokens",
    "tool_calls": "tool_use",
    "function_call": "tool_use",
}


def _stop_reason(completion: Completion) -> str:
    """What the Messages shape prints. `end_turn` for a provider that reported
    nothing is the constant this route printed before the reason existed — the
    wire has no word for «unreported»."""
    if completion.finish_reason is None:
        return "end_turn"
    return _STOP_REASONS.get(completion.finish_reason, completion.finish_reason)


def _anthropic_output(completion: Completion) -> Dict[str, Any]:
    """`output_tokens_details` only when thinking was counted: the SDK's field is optional."""
    output, thinking = _output_tokens(completion)
    usage: Dict[str, Any] = {"output_tokens": output}
    if thinking is not None:
        usage["output_tokens_details"] = {"thinking_tokens": thinking}
    return usage


def _anthropic_input(completion: Completion) -> Dict[str, Any]:
    """Anthropic's `input_tokens` is the prompt read fresh, beside
    `cache_read_input_tokens`; a client sums them, so with a measured hit the
    prompt is split and never repeated. Unmeasured: the whole prompt, no field."""
    prompt = completion.prompt_tokens or 0
    hit = _cached(completion)
    if hit is None:
        return {"input_tokens": prompt}
    return {"input_tokens": prompt - hit, "cache_read_input_tokens": hit}


def _anthropic_usage(completion: Completion) -> Dict[str, Any]:
    return {**_anthropic_input(completion), **_anthropic_output(completion)}


def _message_content(completion: Completion) -> List[Dict[str, Any]]:
    """The text block — always, unless the turn is calls alone — then one
    `tool_use` block per call, as the door returned them."""
    blocks: List[Dict[str, Any]] = []
    if completion.text or not completion.tool_calls:
        blocks.append({"type": "text", "text": completion.text})
    blocks.extend(
        {"type": "tool_use", "id": call.get("id"), "name": call.get("name"), "input": call.get("input") or {}}
        for call in completion.tool_calls
    )
    return blocks


def _message_json(completion: Completion) -> Dict[str, Any]:
    # `model` echoes the alias, as the OpenAI shape does.
    return {
        "id": f"msg_{completion.request_id}",
        "type": "message",
        "role": "assistant",
        "model": completion.alias,
        "content": _message_content(completion),
        "stop_reason": _stop_reason(completion),
        "stop_sequence": None,
        "usage": _anthropic_usage(completion),
    }


# The stream events, in the order the wire wants them.


def _message_head(request_id: str, alias: str, *, input_usage: Dict[str, Any]) -> Dict[str, Any]:
    return {"type": "message_start", "message": {
        "id": f"msg_{request_id}", "type": "message", "role": "assistant", "model": alias,
        "content": [], "stop_reason": None, "stop_sequence": None,
        "usage": {**input_usage, "output_tokens": 0},
    }}


def _content_block_start(index: int) -> Dict[str, Any]:
    return {"type": "content_block_start", "index": index, "content_block": {"type": "text", "text": ""}}


def _text_delta(index: int, text: str) -> Dict[str, Any]:
    return {"type": "content_block_delta", "index": index, "delta": {"type": "text_delta", "text": text}}


def _content_block_stop(index: int) -> Dict[str, Any]:
    return {"type": "content_block_stop", "index": index}


def _message_delta(completion: Completion) -> Dict[str, Any]:
    # Cumulative, as the wire defines it: the input count travels here too,
    # because the head may have left before the door had counted anything.
    return {
        "type": "message_delta",
        "delta": {"stop_reason": _stop_reason(completion), "stop_sequence": None},
        "usage": _anthropic_usage(completion),
    }


def _message_stop() -> Dict[str, Any]:
    return {"type": "message_stop"}


def _sse_event(event: Dict[str, Any]) -> bytes:
    """One event as two lines and a blank one; the event name is its `type`."""
    return f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode("utf-8")


def _system_blocks(content: Any) -> List[Any]:
    """`system`-shaped content as the blocks a fold concatenates: a string
    becomes one text block, a list travels block by block as the client wrote
    it, so `cache_control` and every other field of a block survives."""
    if content is None:
        return []
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    return list(content)


def _folded_system(system: Any, lifted: List[Any]) -> Any:
    """The top-level `system` with the contents of the `role: "system"`
    messages after it, in the order they stood in `messages`.

    Strings all the way through stay a string, joined as `_openai_messages`
    joins its system turns — both halves of the door answer the same shape
    the same way. The moment either side carries blocks the fold is a block
    list instead, because a block holds fields a string cannot.
    """
    if not lifted:
        return system
    parts = [system, *lifted]
    if all(part is None or isinstance(part, str) for part in parts):
        return "\n\n".join(part for part in parts if part)
    blocks: List[Any] = []
    for part in parts:
        blocks.extend(_system_blocks(part))
    return blocks


def _anthropic_request(body: Dict[str, Any], *, max_image_bytes: int = 0, path: str = ""
                       ) -> Tuple[Any, List[Dict[str, Any]], List[Dict[str, Any]]]:
    """The request's `system`, `messages` and images, or a 400 saying what is
    wrong with them. Shape only: the turns travel to the provider un-flattened
    and whoever cannot take them that way renders them. An `image` block in a
    user turn is checked here and stays where it stands, because the tools
    path hands the turns to a provider whose converter carries it in its turn;
    it is also copied onto the flat `images` list, which is what the vision
    entry point and the peer wire carry beside the prompt. An image a tool
    returned inside a `tool_result` is neither checked nor copied here.

    A `role: "system"` message is lifted out of `messages`, into the top-level
    `system`, rather than refused: the Claude Code VS Code extension sends its
    environment block there and the CLI sends none, and one door serves both.
    Only `system` is lifted — any other role outside {user, assistant} keeps
    its refusal.
    """
    system = body.get("system")
    if system is not None and not isinstance(system, (str, list)):
        raise GatewayError(400, "'system' must be a string or an array of text blocks", "invalid_request_error")
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise GatewayError(400, "'messages' must be a non-empty array", "invalid_request_error")
    images: List[Dict[str, Any]] = []
    turns: List[Dict[str, Any]] = []
    lifted: List[Any] = []
    for position, message in enumerate(messages):
        if not isinstance(message, dict):
            raise GatewayError(400, "each message must be an object with 'role' and 'content'", "invalid_request_error")
        role = message.get("role")
        if role not in ("user", "assistant", "system"):
            raise GatewayError(
                400, "each message's 'role' must be 'user' or 'assistant'; the system prompt goes in 'system'",
                "invalid_request_error",
            )
        content = message.get("content")
        if not isinstance(content, (str, list)):
            raise GatewayError(
                400, "each message's 'content' must be a string or an array of blocks", "invalid_request_error",
            )
        if role == "system":
            if not isinstance(content, str) and any(
                isinstance(block, dict) and block.get("type") == "image" for block in content
            ):
                raise GatewayError(
                    400, f"messages[{position}] is a system turn carrying an image; an image crosses the "
                    "gateway in a user turn only",
                    "invalid_request_error",
                )
            lifted.append(content)
            continue
        if isinstance(content, str) or not any(
            isinstance(block, dict) and block.get("type") == "image" for block in content
        ):
            turns.append(message)
            continue
        if role != "user":
            raise GatewayError(
                400, f"messages[{position}] is an assistant turn carrying an image; an image crosses the "
                "gateway in a user turn only",
                "invalid_request_error",
            )
        for index, block in enumerate(content):
            if isinstance(block, dict) and block.get("type") == "image":
                images.append(_image_from_anthropic_source(
                    block.get("source"), what=f"messages[{position}] content[{index}]",
                    max_bytes=max_image_bytes,
                ))
        turns.append(message)
    if lifted:
        folded = _folded_system(system, lifted)
        # Counted, never quoted: a diagnostic line and not a transcript.
        logger.debug(
            "gateway %s: folded %d 'system' message(s), %d block(s), into 'system'",
            path or MESSAGES_PATH, len(lifted),
            sum(len(_system_blocks(content)) for content in lifted),
        )
        return folded, turns, images
    return system, turns, images


def _anthropic_tools(body: Dict[str, Any]) -> Optional[List[Dict[str, Any]]]:
    """The request's `tools` as the door takes them — `name`, `description`,
    `input_schema`, the three keys the providers' converters read — or None
    when there are none or `tool_choice` is `none`, honoured by omission. A
    server tool (`type: web_search_...`) runs on Anthropic's side and is
    refused rather than dropped; so is any `tool_choice` this node cannot
    honour (`any`, `tool`, `disable_parallel_tool_use`)."""
    tools = body.get("tools")
    if tools is None:
        tools = []
    if not isinstance(tools, list):
        raise GatewayError(400, "'tools' must be an array", "invalid_request_error")
    for position, tool in enumerate(tools):
        if not isinstance(tool, dict) or not isinstance(tool.get("name"), str) or not tool["name"]:
            raise GatewayError(
                400, f"tools[{position}] must be {{name, description, input_schema}}", "invalid_request_error",
            )
        kind = tool.get("type")
        if kind not in (None, "custom"):
            raise GatewayError(
                400,
                f"tools[{position}] ({tool['name']}) is of type {kind!r}: a server tool runs on Anthropic's side "
                "and is not served here; only custom tools with an input_schema cross the gateway",
                "invalid_request_error",
            )
    choice = body.get("tool_choice")
    if choice is not None:
        if not isinstance(choice, dict) or choice.get("type") not in ("auto", "any", "tool", "none"):
            raise GatewayError(400, "'tool_choice' must be {type: auto | any | tool | none}", "invalid_request_error")
        if choice.get("disable_parallel_tool_use") is True:
            raise GatewayError(
                400, f"tool_choice.disable_parallel_tool_use {_CANNOT_LIMIT_PARALLEL}", "invalid_request_error",
            )
        if choice["type"] in ("any", "tool"):
            raise GatewayError(400, f"tool_choice {json.dumps(choice)} {_CANNOT_FORCE}", "invalid_request_error")
        if choice["type"] == "none":
            tools = []
    if not tools:
        return None
    return [
        {
            "name": tool["name"],
            "description": tool.get("description") or "",
            "input_schema": tool.get("input_schema") or {"type": "object", "properties": {}},
        }
        for tool in tools
    ]
