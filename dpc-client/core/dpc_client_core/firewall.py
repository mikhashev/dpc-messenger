# dpc-client/core/dpc_client_core/firewall.py

import json
import logging
import math
import os
import re
from dataclasses import dataclass
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime, timezone
from pathlib import Path
from typing import List, Dict, FrozenSet, Mapping, NamedTuple, Tuple, Any, Iterable, Iterator, Optional, Set, Union
import fnmatch
from copy import deepcopy

from dpc_protocol.pcm_core import PersonalContext  # For wildcard matching

logger = logging.getLogger(__name__)

_SUPPRESS_EXTENDED_PATH_DENIAL_LOG: ContextVar[bool] = ContextVar(
    "_SUPPRESS_EXTENDED_PATH_DENIAL_LOG", default=False
)


@contextmanager
def suppress_extended_path_denial_log() -> Iterator[None]:
    """Silence extended-path denial audit logging during read-only Tier 1 probes."""
    token = _SUPPRESS_EXTENDED_PATH_DENIAL_LOG.set(True)
    try:
        yield
    finally:
        _SUPPRESS_EXTENDED_PATH_DENIAL_LOG.reset(token)


def is_extended_path_denial_log_suppressed() -> bool:
    """Whether extended-path denial logging is currently suppressed in this context."""
    return bool(_SUPPRESS_EXTENDED_PATH_DENIAL_LOG.get())

# Suffixes of keys that live inside a `tools` block but are NOT tools: they are
# per-tool settings named `<tool>_<setting>`. `_group_allowed` is a convention
# open to every tool (agent.py builds the key from the tool name), so matching a
# fixed pair of names would silently mis-classify `browse_page_group_allowed`
# and friends — and the prune below would then delete them as unknown tools.
#
# Every place that walks a tools dict has to skip these: before this lived in
# one place the validator skipped two of them by name while the tools map
# coerced them to booleans, so the same key was metadata in one reader and a
# pseudo-tool in another.
TOOL_SETTING_SUFFIXES = ('_group_allowed', '_tier1_whitelist')

# Where those settings live once migrated out of `tools`:
# tool_settings: {"run_shell": {"group_allowed": bool, "tier1_whitelist": [...]}}
TOOL_SETTINGS_KEY = 'tool_settings'

# The model-backed music steps a peer may run on this node's engines (ADR-054 D1:
# the call kinds of its table). `music.steps` names the shared ones; empty = none.
MUSIC_STEPS = (
    "acestep.generate", "acestep.cover", "acestep.repaint",
    "yue2.synth", "yue2.transcribe", "yue2.tokenize",
    "describe", "judge",
)
# `music.peer_wait_s`: the longest one admitted peer call may run here (ADR-054 Q1, the owner's default).
MUSIC_PEER_WAIT_S_DEFAULT = 1800

# A node id as dpc_protocol.crypto.generate_node_id writes it: the first 32 hex
# of the SHA-256 of the public key. A reinstall makes a new key and a new id,
# so a block by id does not outlive the peer's reinstall. One pattern, the
# protocol's (`is_valid_node_id` guards every certificate path with it).
from dpc_protocol.crypto import NODE_ID_RE  # noqa: E402


def is_blocked_by(firewall: Any, node_id: Any) -> bool:
    """Whether `firewall` blocks `node_id` (`blocked_nodes`); False without one.

    For callers that may hold no firewall or a test double: only a real
    `True` from `ContextFirewall.is_blocked` counts.
    """
    check = getattr(firewall, "is_blocked", None)
    if not callable(check):
        return False
    try:
        return check(node_id) is True
    except Exception:
        return False


class OwnNodeGroup(NamedTuple):
    """The own node group an agent (or the node) uses: see `get_own_node_group`."""
    name: Optional[str]
    nodes: FrozenSet[str]
    source: str  # 'profile', 'node' or 'none'
    why: str     # why `nodes` is empty; '' when the group was found


def get_own_node_group(firewall: Any, profile_name: Optional[str] = None) -> OwnNodeGroup:
    """The own node group of an agent profile, or of the node with no profile (ADR-048
    Amendment 2): the profile's `memory.own_node_group` when present and not null, else
    `dpc_agent.memory.own_node_group`. A profile value replaces the node's, never merges
    with it, and a broken one gives no own nodes instead of falling back to the node's.

    Reads `firewall.rules` and `firewall.node_groups` now, so a save applies to the next call.
    """
    rules = getattr(firewall, "rules", None)
    rules = rules if isinstance(rules, dict) else {}
    groups = getattr(firewall, "node_groups", None)
    groups = groups if isinstance(groups, dict) else {}

    def memory_of(block: Any) -> Dict[str, Any]:
        mem = block.get("memory") if isinstance(block, dict) else None
        return mem if isinstance(mem, dict) else {}

    profiles = rules.get("agent_profiles")
    profile = profiles.get(profile_name) if profile_name and isinstance(profiles, dict) else None
    name = memory_of(profile).get("own_node_group")
    source, where = "profile", "memory.own_node_group"
    if name is None:
        name = memory_of(rules.get("dpc_agent")).get("own_node_group")
        source, where = "node", "dpc_agent.memory.own_node_group"
    if name is None:
        return OwnNodeGroup(None, frozenset(), "none", "memory.own_node_group is not set")
    if not isinstance(name, str) or not name:
        return OwnNodeGroup(None, frozenset(), source, f"{where} is not a group name")
    if name.startswith("_") or name not in groups:
        # Save refuses this; a hand edit can still leave it.
        return OwnNodeGroup(name, frozenset(), source, f"'{name}' is not in node_groups")
    members = groups.get(name)
    nodes = frozenset(n for n in members if isinstance(n, str)) if isinstance(members, (list, tuple, set)) \
        else frozenset()
    return OwnNodeGroup(name, nodes, source, "")


def _own_node_group_error(memory: Dict[str, Any], where: str,
                          config_dict: Dict[str, Any]) -> Optional[str]:
    """The save error for `<where>.own_node_group`, or None: absent and null pass, anything
    else must name a group in the config's `node_groups`."""
    name = memory.get('own_node_group')
    if name is None:
        return None
    node_groups = config_dict.get('node_groups')
    known = {k for k in node_groups if isinstance(k, str) and not k.startswith('_')} \
        if isinstance(node_groups, dict) else set()
    if not isinstance(name, str) or not name:
        return f"'{where}.own_node_group' must be the name of a node group"
    if name not in known:
        return (f"'{where}.own_node_group' names '{name}', which is not in "
                "node_groups (add it under Firewall Rules → Node Groups first)")
    return None


def _is_tool_key(name: str) -> bool:
    """True for keys in a `tools` block that name an actual tool."""
    return not name.startswith('_') and not name.endswith(TOOL_SETTING_SUFFIXES)


# A removed tool -> the tool that took it in. At start its value in each `tools` block is
# carried to that tool when the block does not name it yet, before the prune drops the old key,
# so an agent keeps what the person allowed (ADR-057 D4).
REPLACED_TOOLS = {
    'comfyui_queue_status': 'comfyui_capabilities',  # ADR-057 S2a
}

# Tool names that are no longer registered but are still accepted in config:
# older keys that the loader maps onto the tools that replaced them.
LEGACY_TOOL_ALIASES = frozenset({
    'repo_read', 'repo_write_commit', 'drive_read', 'drive_write',
    'extended_path_read', 'extended_path_write',
    'repo_list', 'drive_list', 'extended_path_list',
}) | frozenset(REPLACED_TOOLS)

_known_tool_names_cache: Optional[Set[str]] = None


def _known_tool_names() -> Optional[Set[str]]:
    """Tool names the validator will recognise, straight from the registry.

    This used to be a hand-maintained set in the validator — a third copy
    of "which tools exist", after ToolEntry and the config itself. It fell
    behind: on the live config it called 24 registered tools "unknown …
    may be from older config" (every browser_*, every comfyui_*, the
    session-archive readers), 244 warnings in one startup, advising the
    reader to treat live permissions as leftovers.

    Returns None when the registry cannot be trusted — unreadable, or a
    module failed to import — because then "not in the registry" says
    nothing about the name and the warning would be noise again.
    """
    global _known_tool_names_cache
    if _known_tool_names_cache is not None:
        return _known_tool_names_cache
    try:
        from .dpc_agent.tools.registry import ToolRegistry
        registry = ToolRegistry()
        if registry.load_failures:
            return None
        _known_tool_names_cache = set(registry._entries) | set(LEGACY_TOOL_ALIASES)
        return _known_tool_names_cache
    except Exception as e:
        logger.error("Cannot read tool registry for validation: %s", e, exc_info=True)
        return None


# What this node serves, in two lists (ADR-041 D5). Each key is one constant
# so a rename is one line. `serving_alias` was the single form; alone it is
# still folded into `serving_local` at load, and beside the list it names which
# local entry a request naming no alias is served from (ADR-044 point 9).
SERVING_LOCAL_KEY = 'serving_local'
SERVING_VENDOR_KEY = 'serving_vendor'
VENDOR_QUOTAS_KEY = 'vendor_quotas'
# ADR-041 D5, amendment 2026-09-29: the guest ceiling on a subscription-billed
# vendor alias, counted in the vendor's own request/token units rather than
# money (see guest_vendor_quota.py). Keyed by alias, like VENDOR_QUOTAS_KEY.
VENDOR_REQUEST_QUOTAS_KEY = 'vendor_request_quotas'
VENDOR_TOKEN_QUOTAS_KEY = 'vendor_token_quotas'
VENDOR_OWNER_RESERVE_KEY = 'vendor_owner_reserve'
SERVING_ALIAS_KEY = 'serving_alias'

# Which provider types may stand in which list, by the resource they spend:
# a local type's is the card, a vendor type's is money and needs a ceiling.
# The UI's LOCAL_SERVING_TYPES (inferenceSharing.ts) means what the door offers peers, not this.
# The last two are somebody else's model and belong in neither (D7 part 1).
LOCAL_PROVIDER_TYPES = frozenset({'ollama', 'llamacpp_server', 'strata', 'local_whisper'})
# A local type that transcribes and does not chat: it may stand in serving_local
# for a peer's transcription, but it answers no chat completion (gateway.serves_chat)
# and extracts no knowledge (knowledge_routing).
TRANSCRIPTION_ONLY_PROVIDER_TYPES = frozenset({'local_whisper'})
VENDOR_PROVIDER_TYPES = frozenset({
    'openai_compatible', 'anthropic', 'zai', 'deepseek', 'neuraldeep', 'gemini', 'github_models',
    'gigachat',
})
UNSERVABLE_PROVIDER_TYPES = frozenset({'dpc_agent', 'remote_peer'})

# The owner's tariff (ADR-041 D3, amendment): rates per 1M tokens in each
# alias's currency, dated per alias, and the subset of the allowed peers who
# get them at zero. Beside the serving lists because they answer the next
# question about the same aliases — what a call on them costs the caller.
COMPUTE_CURRENCY_KEY = 'currency'
SERVING_TARIFF_KEY = 'serving_tariff'
# alias -> ISO 4217 code, over the provider's unit and the node default. Named
# after the row column it ends up in, because it is that value, declared.
TARIFF_CURRENCY_KEY = 'tariff_currency'
TARIFF_CURRENCY_EXPLICIT = 'explicit'
TARIFF_CURRENCY_PROVIDER = 'provider'
TARIFF_CURRENCY_NODE = 'node'
FREE_NODES_KEY = 'free_nodes'
# The lists of node ids, in any section, by which the owner lets a node in or sends to it.
NODE_ALLOW_LISTS = ('allow_nodes', 'send_to_nodes')
FREE_GROUPS_KEY = 'free_groups'

# `file_transfer.proved_connection`: the entry that decides for a sender no node
# or group entry names while this node holds a proved connection with it
# (`p2p_manager.PROVED_CONNECTION_TYPES`, direct TLS). Shaped like a node entry,
# plus one value a node entry does not take: `file_transfer.allow` = "ask".
#
# "Proved" means the peer proved it holds the key of its own node id during the
# TLS handshake. It does not mean the two people know each other: an inbound
# direct connection is accepted from any DPC node that can reach the port, and
# where a DHT is configured it hands a node's address to anyone who asks for its
# node id. So the default is "ask":
# the first file from a sender no entry names is put to the user, a proved
# connection included, and "Always allow" there writes a node entry. "allow"
# here means every directly connected peer may send within the limits below
# without a question; the owner opts in. The limits are not applied while the
# value is "ask" (the user sees the file) — they are what "Always allow" copies
# into the node entry it writes. Mike's call, 2026-10-25.
# The default stands in when the key is absent, so an older rules file asks too.
FILE_TRANSFER_PROVED_CONNECTION_KEY = 'proved_connection'
FILE_TRANSFER_PROVED_CONNECTION_DEFAULT = {
    "file_transfer.allow": "ask",
    "file_transfer.max_size_mb": 1000,
    "file_transfer.allowed_mime_types": ["*"],
}
# The values `file_transfer.proved_connection.file_transfer.allow` takes.
FILE_TRANSFER_PROVED_CONNECTION_ALLOW_VALUES = ('allow', 'ask', 'deny')

# `knowledge_extraction.send_without_asking`: the targets the owner chose "don't
# ask again" for in the Extract Knowledge question (consent_required). Each entry
# is the target's facts. For a local alias a yes holds only while all of them
# still match, so the same alias at another URL, host scope, type or kind asks
# again; for a peer it is bound to the alias and the peer alone. The fields are
# `knowledge_routing.CONSENT_TARGET_FIELDS` (a test keeps the two in step). Written
# through the editor's own save by `KnowledgeService`; the editor shows the
# entries with a Remove button. Mike's call, 2026-11-14; the names are proposed.
KNOWLEDGE_EXTRACTION_KEY = 'knowledge_extraction'
SEND_WITHOUT_ASKING_KEY = 'send_without_asking'
KNOWLEDGE_EXTRACTION_ENTRY_FIELDS = (
    'provider_alias', 'provider_type', 'provider_kind', 'host_scope', 'compute_host', 'url',
)

# ISO 4217 List One (current currencies and funds) as published by SIX, the
# standard's maintenance agency: list-one.xml, Pblshd="2026-01-01", 178 codes.
# Two of them are left out on purpose — XXX «no currency» and XTS «for
# testing» are placeholders, not a unit an owner can price in. Fund codes
# (BOV, CHE, …) and the X-codes for metals and units of account are kept: the
# table says what the standard says, and the owner chooses.
ISO_4217_CODES = frozenset((
    'AED', 'AFN', 'ALL', 'AMD', 'AOA', 'ARS', 'AUD', 'AWG', 'AZN', 'BAM', 'BBD', 'BDT',
    'BHD', 'BIF', 'BMD', 'BND', 'BOB', 'BOV', 'BRL', 'BSD', 'BTN', 'BWP', 'BYN', 'BZD',
    'CAD', 'CDF', 'CHE', 'CHF', 'CHW', 'CLF', 'CLP', 'CNY', 'COP', 'COU', 'CRC', 'CUP',
    'CVE', 'CZK', 'DJF', 'DKK', 'DOP', 'DZD', 'EGP', 'ERN', 'ETB', 'EUR', 'FJD', 'FKP',
    'GBP', 'GEL', 'GHS', 'GIP', 'GMD', 'GNF', 'GTQ', 'GYD', 'HKD', 'HNL', 'HTG', 'HUF',
    'IDR', 'ILS', 'INR', 'IQD', 'IRR', 'ISK', 'JMD', 'JOD', 'JPY', 'KES', 'KGS', 'KHR',
    'KMF', 'KPW', 'KRW', 'KWD', 'KYD', 'KZT', 'LAK', 'LBP', 'LKR', 'LRD', 'LSL', 'LYD',
    'MAD', 'MDL', 'MGA', 'MKD', 'MMK', 'MNT', 'MOP', 'MRU', 'MUR', 'MVR', 'MWK', 'MXN',
    'MXV', 'MYR', 'MZN', 'NAD', 'NGN', 'NIO', 'NOK', 'NPR', 'NZD', 'OMR', 'PAB', 'PEN',
    'PGK', 'PHP', 'PKR', 'PLN', 'PYG', 'QAR', 'RON', 'RSD', 'RUB', 'RWF', 'SAR', 'SBD',
    'SCR', 'SDG', 'SEK', 'SGD', 'SHP', 'SLE', 'SOS', 'SRD', 'SSP', 'STN', 'SVC', 'SYP',
    'SZL', 'THB', 'TJS', 'TMT', 'TND', 'TOP', 'TRY', 'TTD', 'TWD', 'TZS', 'UAH', 'UGX',
    'USD', 'USN', 'UYI', 'UYU', 'UYW', 'UZS', 'VED', 'VES', 'VND', 'VUV', 'WST', 'XAD',
    'XAF', 'XAG', 'XAU', 'XBA', 'XBB', 'XBC', 'XBD', 'XCD', 'XCG', 'XDR', 'XOF', 'XPD',
    'XPF', 'XPT', 'XSU', 'XUA', 'YER', 'ZAR', 'ZMW', 'ZWG',
))

# `from` is a calendar day and nothing looser: `date.fromisoformat` would also
# take `20260901`, which is not what a hand edit means to write.
_ISO_DATE = re.compile(r'^\d{4}-\d{2}-\d{2}$')


def parse_iso_date(text: Any) -> Optional[date]:
    """`YYYY-MM-DD` as a date, or None for anything else."""
    if not isinstance(text, str) or not _ISO_DATE.match(text):
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


@dataclass(frozen=True)
class TariffEntry:
    """One dated line of an alias's tariff: rates per 1M tokens from a day on."""
    from_date: date
    in_per_1m: float
    out_per_1m: float


@dataclass(frozen=True)
class AppliedTariff:
    """What a call is charged at: the entry that applied on its day, in the
    node's currency. `at` is that entry's `from`, so a row can name which line
    of the declaration priced it."""
    in_per_1m: float
    out_per_1m: float
    currency: str
    at: date


def onward_sharing_refusal(key: str, alias: str, provider_type: Optional[str]) -> Optional[str]:
    """Why `alias` may be served from neither door, or None (ADR-041 D7 part 1).

    A `remote_peer` or `dpc_agent` alias is somebody else's model: sharing is
    a permission between two nodes and does not travel, so what is shared is
    not shared onward. One predicate and one sentence for the gateway
    (`ContextFirewall.classify_serving_lists`) and the P2P door
    (`P2PCoordinator.handle_inference_request`), because the door has no
    registry when the rules are parsed and must ask at request time.
    """
    if provider_type in UNSERVABLE_PROVIDER_TYPES:
        return (
            f"compute.{key} names '{alias}', whose provider type is {provider_type}: somebody "
            "else's model may not be shared onward (ADR-041 D7)"
        )
    return None


@dataclass(frozen=True)
class ServingLists:
    """The two lists after classification: what the doors may serve."""
    local: Tuple[str, ...]
    vendor: Tuple[str, ...]
    quotas: Dict[str, float]  # alias -> amount per day, per caller, in the alias's billing currency
    # Aliases the lists name that the loaded registry does not carry, as
    # (list key, alias): left out of `local`/`vendor`, so `owner_of` answers
    # None for them, the not-served answer of each door (ADR-041 D5, 2026-11-11).
    absent: Tuple[Tuple[str, str], ...] = ()

    def owner_of(self, alias: str) -> Optional[str]:
        """`"local"`, `"vendor"`, or None for an alias in neither list."""
        if alias in self.local:
            return 'local'
        if alias in self.vendor:
            return 'vendor'
        return None


def _split_tool_setting(name: str) -> Optional[Tuple[str, str]]:
    """`run_shell_group_allowed` -> ('run_shell', 'group_allowed')."""
    for suffix in TOOL_SETTING_SUFFIXES:
        if name.endswith(suffix) and len(name) > len(suffix):
            return name[: -len(suffix)], suffix.lstrip('_')
    return None


# ADR-049 Decision 3 and 6: the entries a node group's (or a node's) rules use for an agent.
AGENT_LAYER_ENTRY = "memory_layers"
AGENT_LAYERS = ("L5", "L6", "EXT")
SHAREABLE_SKILLS_ENTRY = "skills:shareable"


def _agent_entry_error(resource_path: str) -> str:
    """Why an entry for an agent is malformed, or "" (other entries are not judged here)."""
    head, _, part = str(resource_path).partition(":")
    if head == AGENT_LAYER_ENTRY and part not in AGENT_LAYERS:
        return f"'{resource_path}' names no memory layer (one of {', '.join(AGENT_LAYERS)})"
    if head == "skills" and resource_path != SHAREABLE_SKILLS_ENTRY:
        return f"'{resource_path}' is not '{SHAREABLE_SKILLS_ENTRY}'"
    return ""


class ContextFirewall:
    """
    Parses and evaluates privacy_rules.json to control access to context data.
    """
    def __init__(self, access_file_path: Path):
        self.access_file_path = access_file_path
        self._ensure_file_exists()
        self._load_rules()

    def _load_rules(self):
        """Load and parse rules from JSON file."""
        try:
            rules_text = self.access_file_path.read_text()
            self.rules: Dict[str, Any] = json.loads(rules_text)
        except json.JSONDecodeError as e:
            raise ValueError(f"Invalid JSON in firewall rules: {e}")
        except Exception as e:
            raise ValueError(f"Failed to load firewall rules: {e}")

        # Parse file groups (aliases for groups of files) — skip _comment keys
        self.file_groups: Dict[str, List[str]] = {
            k: v for k, v in self.rules.get('file_groups', {}).items()
            if not k.startswith('_') and isinstance(v, list)
        }

        # Parse node groups (which nodes belong to which groups) — skip _comment keys
        self.node_groups: Dict[str, List[str]] = {
            k: v for k, v in self.rules.get('node_groups', {}).items()
            if not k.startswith('_') and isinstance(v, list)
        }

        # Nodes this node refuses outright: no session, no dial, their group
        # posts relayed nowhere and waking nobody. Wins over every allow.
        blocked = self.rules.get('blocked_nodes', [])
        self.blocked_nodes: Set[str] = (
            {n for n in blocked if isinstance(n, str)} if isinstance(blocked, list) else set()
        )

        # Parse compute sharing settings
        self._parse_compute_settings()

        # Parse transcription sharing settings
        self._parse_transcription_settings()

        # Parse music sharing settings (ADR-054 D2)
        self._parse_music_settings()

        # Parse notification settings
        self._parse_notification_settings()

        # Parse DPC agent settings
        self._parse_dpc_agent_settings()

    def _parse_compute_settings(self):
        """Parse compute sharing settings from the config."""
        compute = self.rules.get('compute', {})
        self.compute_enabled = compute.get('enabled', False)
        self.compute_allowed_nodes: List[str] = compute.get('allow_nodes', [])
        self.compute_allowed_groups: List[str] = compute.get('allow_groups', [])
        self.compute_allowed_models: List[str] = compute.get('allowed_models', [])
        # What this node serves, in two lists (ADR-041 D5). The peer used to
        # name the provider itself, which meant a peer could point us at a paid
        # alias; the host designates what is served instead. Empty lists mean
        # we serve nobody — the opposite of `allowed_models`, where empty means
        # all, so it is said out loud here rather than left to be discovered
        # from behaviour. A malformed block is refused here with its reason,
        # as invalid JSON is, rather than read as "share nothing".
        errors = self._compute_list_errors(compute)
        if errors:
            raise ValueError("privacy_rules.json compute: " + "; ".join(errors))
        local = [alias for alias in (compute.get(SERVING_LOCAL_KEY) or [])]
        legacy = compute.get(SERVING_ALIAS_KEY) or None
        if legacy and compute.get(SERVING_LOCAL_KEY) is None:
            local = [legacy]
            logger.warning(
                "compute.%s is deprecated and was read as compute.%s = [%r]; move the "
                "alias into the list in privacy_rules.json",
                SERVING_ALIAS_KEY, SERVING_LOCAL_KEY, legacy,
            )
        self.compute_serving_local: List[str] = local
        # The explicit default (ADR-044 point 9): with two local engines "the
        # first entry" is no choice, so the owner names it. The checks above
        # refused a `serving_alias` that is not in the list.
        self.compute_serving_default: Optional[str] = legacy if legacy in local else None
        self.compute_serving_vendor: List[str] = list(compute.get(SERVING_VENDOR_KEY) or [])
        self.compute_vendor_quotas: Dict[str, float] = {
            alias: float(quota)
            for alias, quota in (compute.get(VENDOR_QUOTAS_KEY) or {}).items()
            if not alias.startswith('_')
        }
        # ADR-041 D5, amendment 2026-09-29 — the guest ceiling in the vendor's
        # own units. Shape validated in `_compute_list_errors`; read as-is
        # here, ints already checked non-negative.
        self.compute_vendor_request_quotas: Dict[str, Dict[str, int]] = {
            alias: dict(entry)
            for alias, entry in (compute.get(VENDOR_REQUEST_QUOTAS_KEY) or {}).items()
            if not alias.startswith('_') and isinstance(entry, dict)
        }
        self.compute_vendor_token_quotas: Dict[str, Dict[str, int]] = {
            alias: dict(entry)
            for alias, entry in (compute.get(VENDOR_TOKEN_QUOTAS_KEY) or {}).items()
            if not alias.startswith('_') and isinstance(entry, dict)
        }
        self.compute_vendor_owner_reserve: Dict[str, float] = {
            alias: float(fraction)
            for alias, fraction in (compute.get(VENDOR_OWNER_RESERVE_KEY) or {}).items()
            if not alias.startswith('_')
        }
        # The tariff (ADR-041 D3, amendment). The shape was checked above; here
        # it is only read. Entries stay in the order written — `tariff_for`
        # sorts — and a free list is a subset of its allow list by the check
        # above, so membership below needs no second look at the door.
        self.compute_currency: Optional[str] = compute.get(COMPUTE_CURRENCY_KEY)
        self.compute_serving_tariff: Dict[str, Tuple[TariffEntry, ...]] = {
            alias: tuple(
                TariffEntry(parse_iso_date(entry['from']), float(entry['in']), float(entry['out']))
                for entry in entries
            )
            for alias, entries in (compute.get(SERVING_TARIFF_KEY) or {}).items()
            if not alias.startswith('_')
        }
        self.compute_tariff_currency: Dict[str, str] = {
            alias: code
            for alias, code in (compute.get(TARIFF_CURRENCY_KEY) or {}).items()
            if not alias.startswith('_')
        }
        self.compute_free_nodes: List[str] = list(compute.get(FREE_NODES_KEY) or [])
        self.compute_free_groups: List[str] = list(compute.get(FREE_GROUPS_KEY) or [])
        # A vendor alias may take its provider's unit, unknown until the
        # providers load, so only the others can be called unitless here.
        unitless = [
            alias for alias in self.compute_serving_tariff
            if alias not in self.compute_tariff_currency and alias not in self.compute_serving_vendor
        ]
        if unitless and self.compute_currency is None:
            logger.warning(
                "compute.%s names %d alias(es) with no currency - neither compute.%s nor "
                "compute.%s is set for them - so no tariff is declared and every call on them is "
                "a gift (tariff null). Set the ISO 4217 code of the unit the rates are in, in "
                "privacy_rules.json under compute.%s, or per alias under compute.%s.",
                SERVING_TARIFF_KEY, len(unitless), COMPUTE_CURRENCY_KEY, TARIFF_CURRENCY_KEY,
                COMPUTE_CURRENCY_KEY, TARIFF_CURRENCY_KEY,
            )
        served = set(self.compute_serving_local) | set(self.compute_serving_vendor)
        for alias in self.compute_serving_tariff:
            if alias not in served:
                logger.warning(
                    "compute.%s prices '%s', which is in neither compute.%s nor compute.%s: the "
                    "tariff is kept, but nothing is served at it until the alias is listed",
                    SERVING_TARIFF_KEY, alias, SERVING_LOCAL_KEY, SERVING_VENDOR_KEY,
                )
        logger.debug("Compute sharing settings updated: enabled=%s, allowed_nodes=%d, allowed_groups=%d, allowed_models=%d, serving_local=%s, serving_vendor=%s",
                     self.compute_enabled, len(self.compute_allowed_nodes),
                     len(self.compute_allowed_groups), len(self.compute_allowed_models),
                     self.compute_serving_local, self.compute_serving_vendor)
        if self.compute_enabled and not self.compute_serving_alias and not self.compute_serving_vendor:
            logger.warning(
                "Compute sharing is enabled but compute.serving_local is empty (and the older "
                "serving_alias unset) — peer inference requests will be refused. Name the alias "
                "this node should serve peers from in privacy_rules.json under compute.serving_local."
            )

    @property
    def compute_serving_alias(self) -> Optional[str]:
        """The default alias the P2P door serves when a peer names none.

        The two doors read one list. Since 2026-09-18 (Mike's call, ADR-041
        amendment) every entry in `serving_local` is served over P2P, not only
        this one; this stays the default for a request that carries no
        provider, and the state line reads it. Since 2026-09-28 the vendor
        list is served over P2P as well, and is never this default: a guest
        that names no alias is not sent to a vendor on the owner's key.

        Since 2026-10-18 (Mike's call, ADR-044 point 9) the owner names it:
        `compute.serving_alias`, which must be one of `serving_local`. Absent,
        the first entry is taken as before, and the P2P door says once that
        the choice was list order.
        """
        if self.compute_serving_default:
            return self.compute_serving_default
        return self.compute_serving_local[0] if self.compute_serving_local else None

    @staticmethod
    def _compute_list_errors(compute: Any) -> List[str]:
        """Why a compute block's serving lists cannot be read, or nothing.

        Shared by the load path (which refuses) and `validate_config` (which
        refuses the save), so the UI and a hand edit are told the same thing.
        Only the shape and the rules that need no provider registry live here;
        classification by provider type is `classify_serving_lists`.
        """
        errors: List[str] = []
        if not isinstance(compute, dict):
            return errors

        def aliases_in(key: str) -> List[str]:
            value = compute.get(key)
            if value is None:
                return []
            if not isinstance(value, list) or not all(isinstance(a, str) and a for a in value):
                errors.append(f"'compute.{key}' must be a list of provider aliases (non-empty strings)")
                return []
            return value

        local = aliases_in(SERVING_LOCAL_KEY)
        vendor = aliases_in(SERVING_VENDOR_KEY)

        quotas = compute.get(VENDOR_QUOTAS_KEY)
        known_quotas: Dict[str, float] = {}
        if quotas is not None:
            if not isinstance(quotas, dict):
                errors.append(f"'compute.{VENDOR_QUOTAS_KEY}' must be an object of alias -> amount per day per caller, in the currency the alias bills in")
            else:
                for alias, quota in quotas.items():
                    if alias.startswith('_'):
                        continue
                    if isinstance(quota, bool) or not isinstance(quota, (int, float)) or quota < 0:
                        errors.append(
                            f"'compute.{VENDOR_QUOTAS_KEY}.{alias}' must be a non-negative amount per day in the currency the alias bills in, got {quota!r}"
                        )
                    else:
                        known_quotas[alias] = float(quota)

        for alias in vendor:
            if alias not in known_quotas:
                errors.append(
                    f"'{alias}' is in compute.{SERVING_VENDOR_KEY} with no ceiling in compute.{VENDOR_QUOTAS_KEY}: "
                    "a vendor alias spends money and is refused without one (ADR-041 D5)"
                )
        for alias in local:
            if alias in vendor:
                errors.append(
                    f"'{alias}' is in both compute.{SERVING_LOCAL_KEY} and compute.{SERVING_VENDOR_KEY}; an alias is bounded "
                    "by the card or by money, not both"
                )

        legacy = compute.get(SERVING_ALIAS_KEY)
        if legacy is not None and not isinstance(legacy, str):
            errors.append(f"'compute.{SERVING_ALIAS_KEY}' must be a provider alias (a string) or null")
        elif legacy and compute.get(SERVING_LOCAL_KEY) is not None:
            if legacy not in local:
                errors.append(
                    f"compute.{SERVING_ALIAS_KEY} = {legacy!r} disagrees with compute.{SERVING_LOCAL_KEY} = {local!r}; "
                    f"it names the local alias a request naming none is served from, so it must be one of "
                    f"the list: add it to {SERVING_LOCAL_KEY}, or choose another"
                )

        errors.extend(ContextFirewall._tariff_errors(compute))
        errors.extend(ContextFirewall._vendor_guest_quota_errors(compute))
        return errors

    @staticmethod
    def _vendor_guest_quota_errors(compute: Dict[str, Any]) -> List[str]:
        """Shape checks for the guest ceiling on a subscription vendor key
        (ADR-041 D5, amendment 2026-09-29). Whether an alias actually *has*
        one of these entries is not checked here — a subscription alias with
        none is refused at request time, not at load, because the load path
        cannot tell a subscription key from a wallet one without a live read
        of the provider (`guest_vendor_quota.py`)."""
        errors: List[str] = []

        def _non_negative_int(value: Any) -> bool:
            return not isinstance(value, bool) and isinstance(value, int) and value >= 0

        request_quotas = compute.get(VENDOR_REQUEST_QUOTAS_KEY)
        if request_quotas is not None:
            if not isinstance(request_quotas, dict):
                errors.append(
                    f"'compute.{VENDOR_REQUEST_QUOTAS_KEY}' must be an object of alias -> "
                    "{per_session, per_week}, request counts per guest"
                )
            else:
                for alias, entry in request_quotas.items():
                    if alias.startswith('_'):
                        continue
                    if not isinstance(entry, dict) or not entry:
                        errors.append(
                            f"'compute.{VENDOR_REQUEST_QUOTAS_KEY}.{alias}' must be an object "
                            "with at least one of per_session, per_week"
                        )
                        continue
                    for field in ("per_session", "per_week"):
                        if field in entry and not _non_negative_int(entry[field]):
                            errors.append(
                                f"'compute.{VENDOR_REQUEST_QUOTAS_KEY}.{alias}.{field}' must be "
                                f"a non-negative integer request count, got {entry[field]!r}"
                            )
                    unknown = set(entry) - {"per_session", "per_week"}
                    if unknown:
                        errors.append(
                            f"'compute.{VENDOR_REQUEST_QUOTAS_KEY}.{alias}' has unknown field(s) "
                            f"{sorted(unknown)!r}: only per_session, per_week"
                        )

        token_quotas = compute.get(VENDOR_TOKEN_QUOTAS_KEY)
        if token_quotas is not None:
            if not isinstance(token_quotas, dict):
                errors.append(
                    f"'compute.{VENDOR_TOKEN_QUOTAS_KEY}' must be an object of alias -> "
                    "{per_day}, a token count per guest per UTC day"
                )
            else:
                for alias, entry in token_quotas.items():
                    if alias.startswith('_'):
                        continue
                    if not isinstance(entry, dict) or "per_day" not in entry:
                        errors.append(
                            f"'compute.{VENDOR_TOKEN_QUOTAS_KEY}.{alias}' must be an object with "
                            "a per_day field"
                        )
                    elif not _non_negative_int(entry["per_day"]):
                        errors.append(
                            f"'compute.{VENDOR_TOKEN_QUOTAS_KEY}.{alias}.per_day' must be a "
                            f"non-negative integer token count, got {entry['per_day']!r}"
                        )

        reserve = compute.get(VENDOR_OWNER_RESERVE_KEY)
        if reserve is not None:
            if not isinstance(reserve, dict):
                errors.append(
                    f"'compute.{VENDOR_OWNER_RESERVE_KEY}' must be an object of alias -> a "
                    "fraction in [0, 1) of each vendor window kept for the owner"
                )
            else:
                for alias, fraction in reserve.items():
                    if alias.startswith('_'):
                        continue
                    if (
                        isinstance(fraction, bool)
                        or not isinstance(fraction, (int, float))
                        or not (0 <= fraction < 1)
                    ):
                        errors.append(
                            f"'compute.{VENDOR_OWNER_RESERVE_KEY}.{alias}' must be a fraction in "
                            f"[0, 1), got {fraction!r}"
                        )
        return errors

    @staticmethod
    def _tariff_errors(compute: Dict[str, Any]) -> List[str]:
        """Why the tariff block cannot be read, or nothing (ADR-041 D3, amendment).

        The currency is checked against the bundled ISO table and not only
        its shape, so `XYZ` is refused with the same sentence as `rub`. A
        free list must be a subset of its allow list: it distinguishes among
        the admitted, it does not admit. An alias priced but not served is
        not an error here — the load path warns about it.
        """
        errors: List[str] = []

        currency = compute.get(COMPUTE_CURRENCY_KEY)
        if currency is not None and (not isinstance(currency, str) or currency not in ISO_4217_CODES):
            errors.append(
                f"'compute.{COMPUTE_CURRENCY_KEY}' must be an ISO 4217 code — three upper-case letters "
                f"from the standard's list, such as 'USD' or 'RUB' — got {currency!r}"
            )

        per_alias = compute.get(TARIFF_CURRENCY_KEY)
        if per_alias is not None and not isinstance(per_alias, dict):
            errors.append(
                f"'compute.{TARIFF_CURRENCY_KEY}' must be an object of alias -> ISO 4217 code, "
                f"got {per_alias!r}"
            )
        elif per_alias:
            for alias, code in per_alias.items():
                if alias.startswith('_'):
                    continue
                if not isinstance(code, str) or code not in ISO_4217_CODES:
                    errors.append(
                        f"'compute.{TARIFF_CURRENCY_KEY}.{alias}' must be an ISO 4217 code — three "
                        f"upper-case letters from the standard's list, such as 'USD' or 'RUB' — "
                        f"got {code!r}"
                    )

        tariff = compute.get(SERVING_TARIFF_KEY)
        if tariff is not None and not isinstance(tariff, dict):
            errors.append(
                f"'compute.{SERVING_TARIFF_KEY}' must be an object of alias -> list of dated entries "
                "{from, in, out}"
            )
        elif tariff:
            for alias, entries in tariff.items():
                if alias.startswith('_'):
                    continue
                where = f"compute.{SERVING_TARIFF_KEY}.{alias}"
                if not isinstance(entries, list):
                    errors.append(f"'{where}' must be a list of dated entries {{from, in, out}}")
                    continue
                seen: Set[str] = set()
                for index, entry in enumerate(entries):
                    if not isinstance(entry, dict):
                        errors.append(f"'{where}[{index}]' must be an object {{from, in, out}}, got {entry!r}")
                        continue
                    day = entry.get('from')
                    if parse_iso_date(day) is None:
                        errors.append(f"'{where}[{index}].from' must be an ISO date YYYY-MM-DD, got {day!r}")
                    elif day in seen:
                        errors.append(f"'{where}' has two entries from {day}; one day has one rate")
                    else:
                        seen.add(day)
                    for field in ('in', 'out'):
                        rate = entry.get(field)
                        if isinstance(rate, bool) or not isinstance(rate, (int, float)):
                            errors.append(
                                f"'{where}[{index}].{field}' must be a non-negative number per 1M tokens, "
                                f"got {rate!r}"
                            )
                        elif not math.isfinite(rate):
                            # `json.loads` reads the bare literals NaN, Infinity and
                            # -Infinity, and NaN fails every comparison — `rate < 0`
                            # below is False for it — so without this line a NaN rate
                            # loads and every amount computed from it is NaN (Zcode,
                            # 2026-09-10). -Infinity was refused by the sign check
                            # alone; the other two were not.
                            errors.append(
                                f"'{where}[{index}].{field}' must be a finite number per 1M tokens, "
                                f"got {rate!r}"
                            )
                        elif rate < 0:
                            errors.append(
                                f"'{where}[{index}].{field}' must be a non-negative number per 1M tokens, "
                                f"got {rate!r}"
                            )

        for free_key, allow_key in ((FREE_NODES_KEY, 'allow_nodes'), (FREE_GROUPS_KEY, 'allow_groups')):
            free = compute.get(free_key)
            if free is None:
                continue
            if not isinstance(free, list) or not all(isinstance(entry, str) and entry for entry in free):
                errors.append(f"'compute.{free_key}' must be a list of non-empty strings")
                continue
            allowed = compute.get(allow_key)
            allowed = allowed if isinstance(allowed, list) else []
            for entry in free:
                if entry not in allowed:
                    errors.append(
                        f"'{entry}' is in compute.{free_key} but not in compute.{allow_key}: a free list "
                        "distinguishes among the peers already allowed, it does not admit (ADR-041 D3)"
                    )
        return errors

    def _is_free_for(self, peer_id: str) -> bool:
        """In `free_nodes`, or in a group `free_groups` names — resolved the way
        `can_request_inference` resolves the allow groups."""
        if peer_id in self.compute_free_nodes:
            return True
        return any(group in self.compute_free_groups for group in self._get_groups_for_node(peer_id))

    def tariff_currency_for(self, alias: str, provider: Any = None) -> Tuple[Optional[str], Optional[str]]:
        """The unit `alias`'s tariff is in, and its source: `explicit`, `provider` or `node`.

        ADR-041 D3, amendment of 2026-09-28: `compute.tariff_currency.<alias>`,
        else for a `serving_vendor` alias what its provider bills in (the
        ceiling's own `vendor_ceiling_currency`), else `compute.currency`,
        else `(None, None)` — no tariff. With no `provider` the provider step
        is skipped: that function would otherwise match the alias name against
        the USD tables. Nothing converts; the rates are numbers in this unit.
        """
        explicit = self.compute_tariff_currency.get(alias)
        if explicit is not None:
            return explicit, TARIFF_CURRENCY_EXPLICIT
        if provider is not None and alias in self.compute_serving_vendor:
            from .dpc_agent.pricing import vendor_ceiling_currency  # pricing imports this module
            billed = vendor_ceiling_currency(alias, provider)
            if billed is not None:
                return billed, TARIFF_CURRENCY_PROVIDER
        if self.compute_currency is not None:
            return self.compute_currency, TARIFF_CURRENCY_NODE
        return None, None

    def tariff_for(
        self, alias: str, *, peer_id: str, at: Union[datetime, date], provider: Any = None,
    ) -> Optional[AppliedTariff]:
        """The tariff a call on `alias` by `peer_id` on the day of `at` is charged at.

        Its unit is `tariff_currency_for(alias, provider)`: pass the provider
        that serves the alias, or a vendor alias is read in the node default.
        None is «not declared» — no currency, or no entry for the alias whose
        `from` is on or before the day — and the call is a gift. The newest
        such entry applies; a free peer gets the same entry at zero, and only
        then: with nothing declared a free peer gets None like everyone else,
        because a free list says who pays nothing of a price, not that there
        is one (ADR-041 D3, amendment). The day is taken in UTC, so a naive
        moment is refused rather than read in whatever zone the process has.
        """
        if isinstance(at, datetime):
            if at.tzinfo is None:
                raise ValueError("tariff_for needs an aware moment; the day is taken in UTC")
            day = at.astimezone(timezone.utc).date()
        else:
            day = at
        currency, _ = self.tariff_currency_for(alias, provider)
        if currency is None:
            return None
        applicable = [entry for entry in self.compute_serving_tariff.get(alias, ()) if entry.from_date <= day]
        if not applicable:
            return None
        entry = max(applicable, key=lambda e: e.from_date)
        if self._is_free_for(peer_id):
            return AppliedTariff(0.0, 0.0, currency, entry.from_date)
        return AppliedTariff(entry.in_per_1m, entry.out_per_1m, currency, entry.from_date)

    def classify_serving_lists(self, provider_types: Mapping[str, Optional[str]]) -> ServingLists:
        """The two lists checked against what each alias's provider is.

        `provider_types` maps alias -> provider `type` for the aliases that
        are loaded. Every alias named in either list must be in it and must be
        of a type its list can hold. Refused, with the reason, are an alias
        that is somebody else's model — `remote_peer`, `dpc_agent` — in either
        list (ADR-041 D7 part 1: what is shared is not shared onward), a
        paying type under `serving_local`, a card type under `serving_vendor`,
        a type the tables do not know, and an alias whose type is None.

        Amended 2026-11-11 (Mike's call): an alias absent from a mapping that
        carries other aliases is dropped with a WARNING and reported in
        `ServingLists.absent`; the rest are served and a call naming it gets
        each door's not-served answer. An EMPTY mapping still refuses, for the
        reason below.

        The refusal is the one an earlier reading of this docstring got
        wrong: an unloaded alias used to keep its place silently, and the
        place is what `owner_of` answers from. So an empty registry — the
        state at early start, before the providers are read — made every
        alias «unknown», and a vendor alias misfiled under `serving_local`
        then answered `owner_of == "local"`, was never asked for a quota, and
        ran on the vendor's key (Ark's review of `11b1de5c`, 2026-09-14). The
        class of an alias is what decides whether money bounds it, so an
        unknown class is a refusal of that alias and not a pass; both callers
        already turn the refusal into a shut door.
        """
        absent: List[Tuple[str, str]] = []
        for key, aliases, allowed, other_key in (
            (SERVING_LOCAL_KEY, self.compute_serving_local, LOCAL_PROVIDER_TYPES, SERVING_VENDOR_KEY),
            (SERVING_VENDOR_KEY, self.compute_serving_vendor, VENDOR_PROVIDER_TYPES, SERVING_LOCAL_KEY),
        ):
            for alias in aliases:
                if alias not in provider_types and provider_types:
                    # A registry that carries other aliases and not this one:
                    # the alias was removed, so it is dropped and named, and
                    # the rest keep serving (ADR-041 D5, 2026-11-11).
                    logger.warning(
                        "compute.%s names '%s', whose provider is not in providers.json (it is "
                        "absent from the loaded registry): it is dropped from the serving lists "
                        "and a call naming it is not served; remove it from privacy_rules.json",
                        key, alias,
                    )
                    absent.append((key, alias))
                    continue
                provider_type = provider_types.get(alias)
                if provider_type is None:
                    raise ValueError(
                        f"compute.{key} names '{alias}', whose provider is not loaded, so what "
                        "bounds it — the card or a daily ceiling in money — cannot be "
                        "established; it is refused rather than served on a guess (ADR-041 D5). "
                        "The registry carries no provider at all at this moment (not up yet), "
                        "or the alias has no type"
                    )
                refusal = onward_sharing_refusal(key, alias, provider_type)
                if refusal:
                    raise ValueError(refusal)
                if provider_type in allowed:
                    continue
                if provider_type in LOCAL_PROVIDER_TYPES | VENDOR_PROVIDER_TYPES:
                    raise ValueError(
                        f"compute.{key} names '{alias}', a {provider_type} provider, which belongs under "
                        f"compute.{other_key} (ADR-041 D5: the card and the vendor key are bounded differently)"
                    )
                raise ValueError(
                    f"compute.{key} names '{alias}', whose provider type {provider_type!r} is classified as "
                    "neither local nor vendor; it is refused rather than guessed at"
                )
        gone = {alias for _, alias in absent}
        return ServingLists(
            local=tuple(a for a in self.compute_serving_local if a not in gone),
            vendor=tuple(a for a in self.compute_serving_vendor if a not in gone),
            quotas={a: q for a, q in self.compute_vendor_quotas.items() if a not in gone},
            absent=tuple(absent),
        )

    def log_own_node_group(self) -> OwnNodeGroup:
        """One line: the node's own node group (ADR-048 Amendment 2), which every agent
        without a value of its own takes, or a warning when it names a missing group."""
        own = get_own_node_group(self, None)
        if own.source == "none":
            logger.info("Node's own node group: not set (dpc_agent.memory.own_node_group); "
                        "agents without a value of their own have no own nodes")
        elif own.why:
            logger.warning("Node's own node group: %s, so the agents that take it have no own nodes",
                           own.why)
        else:
            logger.info("Node's own node group: '%s' (%d node%s)", own.name, len(own.nodes),
                        "" if len(own.nodes) == 1 else "s")
        return own

    def log_compute_sharing_state(self, known_aliases: Optional[Iterable[str]] = None):
        """Say the compute-sharing posture once, where the log can hear it.

        `_parse_compute_settings` warns when sharing is on with no serving
        alias, and on first construction that warning goes nowhere: CoreService
        builds the firewall (`service.py:165`) before `run_service.main`
        configures logging (`run_service.py:431-434`), so every line written
        while the rules are first parsed is discarded. Measured 2026-08-18 —
        after a restart the log held no firewall line at all, and one appeared
        the moment the rules were reloaded through the API. A warning that
        cannot appear is not a warning, so the service repeats the state after
        logging exists.
        """
        if not self.compute_enabled:
            logger.info("Compute sharing: disabled")
        elif not self.compute_serving_alias and not self.compute_serving_vendor:
            logger.warning(
                "Compute sharing is enabled but compute.serving_local is empty (and the older "
                "serving_alias unset) — peer inference requests will be refused. Name the alias "
                "this node should serve peers from in privacy_rules.json under compute.serving_local."
            )
        elif known_aliases is not None and (
                unknown := [a for a in self.compute_serving_local + self.compute_serving_vendor
                            if a not in set(known_aliases)]):
            # A name that resolves to nothing used to read like a name that
            # works: the line below would announce it, the peer-facing provider
            # list would filter to it and come out empty, and the failure would
            # arrive only when a peer asked. Observed 2026-08-21 with
            # `serving_alias` still naming an Ollama alias deleted hours before.
            logger.warning(
                "Compute sharing is enabled and compute.serving_local names %s, which is not a "
                "configured provider — peers are not offered it, and a request that does arrive "
                "is refused on the missing alias. Point it at a live alias in "
                "privacy_rules.json, or turn compute.enabled off.",
                ", ".join(repr(a) for a in unknown),
            )
        else:
            # Every listed alias is served since 2026-09-18, so the line names
            # them all; the first local one is only what a request naming none
            # gets. Vendor aliases reach peers too since 2026-09-28.
            vendor = (
                " and vendor alias(es) %s, whose prompts go to the vendor"
                % ", ".join(repr(a) for a in self.compute_serving_vendor)
                if self.compute_serving_vendor else ""
            )
            default = (
                "; a request naming none gets %r (%s)" % (
                    self.compute_serving_alias,
                    "compute.serving_alias" if self.compute_serving_default else "first in the list",
                )
                if self.compute_serving_alias else ""
            )
            logger.info(
                "Compute sharing: enabled, serving peers from %s%s%s (%d node(s), %d group(s) allowed)",
                ", ".join(repr(a) for a in self.compute_serving_local) or "no local alias",
                vendor, default, len(self.compute_allowed_nodes), len(self.compute_allowed_groups),
            )

    def _parse_transcription_settings(self):
        """Parse transcription sharing settings from the config."""
        transcription = self.rules.get('transcription', {})
        self.transcription_enabled = transcription.get('enabled', False)
        self.transcription_allowed_nodes: List[str] = transcription.get('allow_nodes', [])
        self.transcription_allowed_groups: List[str] = transcription.get('allow_groups', [])
        self.transcription_allowed_models: List[str] = transcription.get('allowed_models', [])
        # The other direction. Letting a peer use our Whisper says nothing about
        # whether our own microphone may leave this machine, so the outgoing
        # permission is its own list and defaults to empty.
        self.transcription_send_to_nodes: List[str] = transcription.get('send_to_nodes', [])
        self.transcription_send_to_groups: List[str] = transcription.get('send_to_groups', [])
        logger.debug("Transcription sharing settings updated: enabled=%s, allowed_nodes=%d, allowed_groups=%d, allowed_models=%d",
                     self.transcription_enabled, len(self.transcription_allowed_nodes),
                     len(self.transcription_allowed_groups), len(self.transcription_allowed_models))

    def _parse_music_settings(self):
        """Parse music sharing settings (ADR-054 D2): off by default, node and group
        allow-lists, the shared steps and the shared adapters (empty = none)."""
        music = self.rules.get('music', {})
        if not isinstance(music, dict):
            music = {}

        def strings(key: str) -> List[str]:
            value = music.get(key)
            return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []

        self.music_enabled: bool = music.get('enabled', False) is True
        self.music_allowed_nodes: List[str] = strings('allow_nodes')
        self.music_allowed_groups: List[str] = strings('allow_groups')
        self.music_steps: List[str] = [s for s in strings('steps') if s in MUSIC_STEPS]
        self.music_adapters: List[str] = strings('adapters')
        # How long one admitted call may run on this node's engines (ADR-054 Q1), seconds.
        wait = music.get('peer_wait_s', MUSIC_PEER_WAIT_S_DEFAULT)
        self.music_peer_wait_s: int = (wait if isinstance(wait, int) and not isinstance(wait, bool) and wait > 0
                                       else MUSIC_PEER_WAIT_S_DEFAULT)
        logger.debug("Music sharing settings updated: enabled=%s, allowed_nodes=%d, allowed_groups=%d, steps=%d",
                     self.music_enabled, len(self.music_allowed_nodes),
                     len(self.music_allowed_groups), len(self.music_steps))

    def _parse_notification_settings(self):
        """Parse notification settings from the config."""
        notifications = self.rules.get('notifications', {})
        self.notifications_enabled = notifications.get('enabled', True)
        self.notification_events: Dict[str, bool] = notifications.get('events', {
            'new_message': True,
            'file_offer': True,
            'file_complete': True,
            'file_cancelled': True,
            'knowledge_proposal': True,
            'knowledge_result': True,
            'session_proposal': True,
            'session_result': True,
            'connection_status': False
        })
        logger.debug("Notification settings updated: enabled=%s, events=%s",
                     self.notifications_enabled, self.notification_events)

    def _get_registered_tool_defaults(self) -> Tuple[Dict[str, bool], int]:
        """Read canonical tool defaults from the ToolEntry registry.

        Single source of truth for `default_enabled` per tool: each
        ToolEntry declares it explicitly at registration. Replaces the
        old hardcoded `all_tools_defaults` dict that used to drift from
        the actual registered tools (e.g. popup_* tools added without
        firewall defaults — see AGENT-TOOL-FIREWALL-DEFAULT-DRIFT).

        Returns (defaults, load_failures) — the second value is the
        number of tool modules that did not import. It travels with the
        defaults rather than on `self` so the prune below cannot be
        called without it: adding keys is safe while that number is
        unknown-but-nonzero, removing them is not.
        """
        try:
            from .dpc_agent.tools.registry import ToolRegistry
            registry = ToolRegistry()
            defaults = {
                entry.name: entry.default_enabled
                for entry in registry._entries.values()
            }
            return defaults, len(registry.load_failures)
        except Exception as e:
            logger.error("Failed to load ToolRegistry defaults: %s", e, exc_info=True)
            # Registry unreadable: report a failure so nothing gets pruned.
            return {}, 1

    def _migrate_tool_settings_out_of_tools(self) -> bool:
        """Move `<tool>_<setting>` keys from `tools` into `tool_settings`.

        `tools` is a map of tool name -> allowed. Settings of a tool were
        stored in the same dict under a compound name, so every reader had
        to know which names were not tools — and they disagreed. After this
        migration a `tools` block contains tool names and nothing else.

        Existing values are moved, never rewritten; a value already present
        at the destination wins and the stale copy is dropped. Returns True
        iff self.rules was modified.
        """
        modified = False

        def migrate_block(container: Dict[str, Any], where: str) -> None:
            nonlocal modified
            tools = container.get('tools')
            if not isinstance(tools, dict):
                return
            for name in [k for k in tools if not k.startswith('_') and not _is_tool_key(k)]:
                split = _split_tool_setting(name)
                if split is None:
                    continue
                tool, setting = split
                value = tools.pop(name)
                settings = container.setdefault(TOOL_SETTINGS_KEY, {}).setdefault(tool, {})
                if setting not in settings:
                    settings[setting] = value
                modified = True
                logger.info("Moved %s.%s -> %s.%s.%s.%s",
                            where, name, where, TOOL_SETTINGS_KEY, tool, setting)

        dpc_agent = self.rules.get('dpc_agent')
        if isinstance(dpc_agent, dict):
            migrate_block(dpc_agent, 'dpc_agent')

        for profile_name, profile in self.rules.get('agent_profiles', {}).items():
            if isinstance(profile, dict):
                migrate_block(profile, f'agent_profiles.{profile_name}')

        return modified

    def get_tool_setting(self, tool_name: str, setting: str,
                         profile_name: Optional[str] = None, default=None,
                         inherit_global: bool = False):
        """Read a per-tool setting (`group_allowed`, `tier1_whitelist`).

        `inherit_global` is **off** by default, and deliberately so: both
        current readers (the group-chat gate on run_shell and the Tier 1
        shell whitelist) have always looked at the agent's own profile and
        nowhere else. Turning inheritance on here would hand every agent
        without a profile the global `run_shell_group_allowed: true` — a
        loosening of the shell gate, not a refactor. Whether these settings
        *should* inherit is a decision, and it is not this migration's.

        Falls back to the pre-migration location (`tools.<tool>_<setting>`)
        so a hand-edited or externally restored file still answers correctly.
        """
        compound = f"{tool_name}_{setting}"

        def read(container: Optional[Dict[str, Any]]):
            if not isinstance(container, dict):
                return None
            settings = container.get(TOOL_SETTINGS_KEY, {})
            if isinstance(settings, dict):
                per_tool = settings.get(tool_name, {})
                if isinstance(per_tool, dict) and setting in per_tool:
                    return per_tool[setting]
            tools = container.get('tools', {})
            if isinstance(tools, dict) and compound in tools:
                return tools[compound]
            return None

        if profile_name:
            value = read(self.rules.get('agent_profiles', {}).get(profile_name))
            if value is not None:
                return value
        if not inherit_global:
            return default
        value = read(self.rules.get('dpc_agent'))
        return default if value is None else value

    def _carry_replaced_tool_values(self, registry_defaults: Dict[str, bool]) -> bool:
        """Give each tool in `REPLACED_TOOLS` the value its removed name has in every `tools`
        block (global and per profile) that does not name it yet; a value already there wins.
        Runs before the seed, which would give it the registry default, and before the prune,
        which drops the old key. Returns True iff self.rules was modified."""
        modified = False

        def carry(tools: Dict[str, Any], where: str) -> None:
            nonlocal modified
            for old, new in REPLACED_TOOLS.items():
                if old in tools and new not in tools and new in registry_defaults:
                    tools[new] = tools[old]
                    modified = True
                    logger.info("Carried %s.%s=%s to %s", where, old, tools[old], new)

        dpc_agent = self.rules.get('dpc_agent')
        if isinstance(dpc_agent, dict) and isinstance(dpc_agent.get('tools'), dict):
            carry(dpc_agent['tools'], 'dpc_agent.tools')
        profiles = self.rules.get('agent_profiles')
        for profile_name, profile in (profiles.items() if isinstance(profiles, dict) else ()):
            if isinstance(profile, dict) and isinstance(profile.get('tools'), dict):
                carry(profile['tools'], f'agent_profiles.{profile_name}.tools')
        return modified

    def _prune_dead_tool_keys(self, registry_defaults: Dict[str, bool],
                              load_failures: int) -> bool:
        """Drop keys from every `tools` block that name no registered tool.

        Counterpart to seeding: that one only ever adds, so names that
        left the code stayed in privacy_rules.json forever
        (`claude_code_edit`, `repo_commit_push`, `extract_links`,
        `transcribe_audio` — the last one a WebSocket command that was
        never an agent tool at all).

        Refuses to run when any tool module failed to import: in that
        state "absent from the registry" means "we could not see it",
        and pruning would silently delete the user's settings for real
        tools. `load_failures` is a required argument rather than state
        on `self` on purpose — a caller cannot reach the deleting branch
        without saying how complete its picture is. Comments
        (`_`-prefixed) and per-tool settings are kept.

        Returns True iff self.rules was modified.
        """
        if not registry_defaults:
            return False
        if load_failures:
            logger.warning(
                "Skipping dead tool key prune: %d tool module(s) failed to load, "
                "so the registry is not a complete list of existing tools",
                load_failures,
            )
            return False

        modified = False

        def prune_block(tools: Dict[str, Any], where: str) -> None:
            nonlocal modified
            for name in [k for k in tools if _is_tool_key(k) and k not in registry_defaults]:
                del tools[name]
                modified = True
                logger.info("Removed dead tool key from %s: %s", where, name)

        dpc_agent = self.rules.get('dpc_agent', {})
        if isinstance(dpc_agent.get('tools'), dict):
            prune_block(dpc_agent['tools'], 'dpc_agent.tools')

        for profile_name, profile in self.rules.get('agent_profiles', {}).items():
            if isinstance(profile, dict) and isinstance(profile.get('tools'), dict):
                prune_block(profile['tools'], f'agent_profiles.{profile_name}.tools')

        return modified

    def _seed_missing_tools_into_rules(
        self, registry_defaults: Optional[Dict[str, bool]] = None
    ) -> bool:
        """Auto-add tools from ToolRegistry that are absent from privacy_rules.

        Walks the global `dpc_agent.tools` block and every
        `agent_profiles.<id>.tools` override; for any tool present in
        the registry but missing from that dict, injects the canonical
        default from ToolEntry.default_enabled. Existing user values
        are NEVER touched — only the *missing* keys are seeded.

        Per-agent profiles are only seeded when they already define a
        `tools` block (the user has opted into per-agent overrides);
        no profile or tools block is auto-created.

        Returns True iff self.rules was modified, signalling the caller
        to persist the file. Drives the closing fix for the dual-source
        drift (old code maintained two dicts in this file that fell out
        of sync; now only the registry decides which keys exist).
        """
        if registry_defaults is None:
            registry_defaults, _ = self._get_registered_tool_defaults()
        if not registry_defaults:
            return False
        modified = False

        dpc_agent = self.rules.setdefault('dpc_agent', {})
        tools = dpc_agent.setdefault('tools', {})
        for name, default in registry_defaults.items():
            if name not in tools:
                tools[name] = default
                modified = True
                logger.info(
                    "Seeded missing tool default into dpc_agent.tools: %s=%s",
                    name, default,
                )

        for profile_name, profile in self.rules.get('agent_profiles', {}).items():
            if not isinstance(profile, dict):
                continue
            profile_tools = profile.get('tools')
            if profile_tools is None:
                continue
            for name, default in registry_defaults.items():
                if name not in profile_tools:
                    profile_tools[name] = default
                    modified = True
                    logger.info(
                        "Seeded missing tool default into agent_profiles.%s.tools: %s=%s",
                        profile_name, name, default,
                    )

        return modified

    def _parse_dpc_agent_settings(self):
        """Parse DPC agent settings from the config."""
        # First, reconcile the stored tools blocks with the registry in both
        # directions: seed tools that landed in ToolRegistry after this
        # privacy_rules.json was created, and drop keys naming tools that no
        # longer exist. Single source of truth: ToolEntry.default_enabled.
        # One registry load feeds both, so the prune sees the same picture —
        # including whether any module failed to import.
        registry_defaults, load_failures = self._get_registered_tool_defaults()
        changed = self._migrate_tool_settings_out_of_tools()
        changed = self._carry_replaced_tool_values(registry_defaults) or changed
        changed = self._seed_missing_tools_into_rules(registry_defaults) or changed
        changed = self._prune_dead_tool_keys(registry_defaults, load_failures) or changed
        if changed:
            try:
                self.access_file_path.write_text(json.dumps(self.rules, indent=2))
                logger.info("Persisted reconciled tool keys to %s", self.access_file_path)
            except Exception as e:
                logger.error("Failed to persist reconciled tool keys: %s", e, exc_info=True)

        dpc_agent = self.rules.get('dpc_agent', {})
        self.dpc_agent_enabled = dpc_agent.get('enabled', True)
        self.dpc_agent_personal_context_access = dpc_agent.get('personal_context_access', False)
        self.dpc_agent_device_context_access = dpc_agent.get('device_context_access', False)
        # 2026-10-30: default-deny like the two above; an explicit value in the file is kept.
        self.dpc_agent_human_knowledge_access = dpc_agent.get('human_knowledge_access', False)

        # Parse tool permissions from config — defaults come from the
        # registry (ToolEntry.default_enabled) and were seeded above.
        # Legacy tool name mapping (S31: 6 tools merged into read_file/write_file; S149: 3 list tools merged into list_dir)
        _legacy_tool_map = {
            'read_file': ['repo_read', 'extended_path_read', 'drive_read'],
            'write_file': ['repo_write_commit', 'extended_path_write', 'drive_write'],
            'list_dir': ['repo_list', 'extended_path_list', 'drive_list'],
        }
        registry_defaults, _ = self._get_registered_tool_defaults()
        tools = dpc_agent.get('tools', {})
        self.dpc_agent_tools: Dict[str, bool] = {}
        for tool_name, default_enabled in registry_defaults.items():
            if tool_name in tools:
                self.dpc_agent_tools[tool_name] = tools.get(tool_name, default_enabled)
            elif tool_name in _legacy_tool_map:
                # Check if any legacy name is present in config
                legacy_val = None
                for legacy_name in _legacy_tool_map[tool_name]:
                    if legacy_name in tools:
                        legacy_val = tools[legacy_name]
                        break
                self.dpc_agent_tools[tool_name] = legacy_val if legacy_val is not None else default_enabled
            else:
                self.dpc_agent_tools[tool_name] = default_enabled

        # Parse sandbox extensions (v0.16.0+ - custom paths outside default sandbox)
        sandbox_extensions = dpc_agent.get('sandbox_extensions', {})
        self.sandbox_read_only_paths: List[str] = sandbox_extensions.get('read_only', [])
        self.sandbox_read_write_paths: List[str] = sandbox_extensions.get('read_write', [])
        # Extended path access gates (S31 UI checkboxes) — per-agent resolution
        # lives in get_extended_{read,write}_enabled(profile_name). Flat attributes
        # were removed in S110 (FIREWALL-EXT-WRITE-PROFILE) to prevent accidental
        # reads that bypass the per-agent profile.

        # Validate and normalize paths
        self.sandbox_read_only_paths = [self._normalize_path(p) for p in self.sandbox_read_only_paths if p]
        self.sandbox_read_write_paths = [self._normalize_path(p) for p in self.sandbox_read_write_paths if p]

        # Parse history settings (v0.22.0+)
        history = dpc_agent.get('history', {})
        self.history_preserve_on_reset = history.get('preserve_on_reset', True)
        self.history_max_archived_sessions = max(0, int(history.get('max_archived_sessions', 0)))

        logger.debug("DPC Agent settings updated: enabled=%s, personal=%s, device=%s, knowledge=%s, tools_count=%d, sandbox_extensions=%d",
                     self.dpc_agent_enabled,
                     self.dpc_agent_personal_context_access,
                     self.dpc_agent_device_context_access,
                     self.dpc_agent_human_knowledge_access,
                     len([t for t in self.dpc_agent_tools.values() if t]),
                     len(self.sandbox_read_only_paths) + len(self.sandbox_read_write_paths))

    def _normalize_path(self, path_str: str) -> str:
        """Normalize a path string for comparison."""
        try:
            p = Path(path_str).expanduser().resolve()
            return str(p)
        except Exception:
            logger.warning(f"Invalid path in sandbox_extensions: {path_str}")
            return ""

    def _get_profile_or_global(self, profile_name: Optional[str], *keys, default=None):
        """
        Read a value from a per-agent profile if present, else from the global dpc_agent section.

        Args:
            profile_name: Agent profile key (typically agent_id), or None for global-only
            *keys: Sequence of dict keys to traverse (e.g. 'history', 'preserve_on_reset')
            default: Value returned when key is absent everywhere
        """
        # Try per-agent profile first
        if profile_name:
            profile = self.rules.get('agent_profiles', {}).get(profile_name)
            if profile is not None:
                val = profile
                for k in keys:
                    if isinstance(val, dict):
                        val = val.get(k)
                    else:
                        val = None
                        break
                if val is not None:
                    return val
        # Fall back to global dpc_agent
        val = self.rules.get('dpc_agent', {})
        for k in keys:
            if isinstance(val, dict):
                val = val.get(k)
            else:
                return default
        return val if val is not None else default

    def get_history_settings(self, profile_name: Optional[str] = None) -> tuple:
        """Return (preserve_on_reset, max_archived_sessions) for an agent profile,
        falling back to global dpc_agent.history when the profile has no override.

        Profile-name that does not match any known agent falls back cleanly to
        global — safe to pass peer/group conversation ids.
        """
        preserve = self._get_profile_or_global(
            profile_name, 'history', 'preserve_on_reset',
            default=self.history_preserve_on_reset)
        max_sessions = self._get_profile_or_global(
            profile_name, 'history', 'max_archived_sessions',
            default=self.history_max_archived_sessions)
        return bool(preserve), max(0, int(max_sessions))

    def get_archive_include_groups(self, profile_name: Optional[str] = None) -> bool:
        """history.archive_include_groups for an agent profile, read like preserve_on_reset
        (profile, then global dpc_agent.history), default False.

        On the owner's turns the session archive tools then also read the archives of
        group conversations whose agents map holds this agent (ARCHIVE-GROUP-ACCESS;
        Mike's call, 2026-11-09). Only a real true opens them.
        """
        val = self._get_profile_or_global(
            profile_name, 'history', 'archive_include_groups', default=False)
        return val is True

    def get_include_group_knowledge(self, profile_name: Optional[str] = None) -> bool:
        """memory.include_group_knowledge for an agent profile, read like
        archive_include_groups (profile, then global dpc_agent.memory), default True.

        On the owner's turns the agent then also sees the group knowledge of every group
        whose agents map lists it under this node (ADR-056 Decision 4; default Mike's
        call, #32). Only a real false closes it.
        """
        val = self._get_profile_or_global(
            profile_name, 'memory', 'include_group_knowledge', default=True)
        return val is not False

    def get_extended_write_enabled(self, profile_name: Optional[str] = None) -> bool:
        """Per-agent extended path write gate (sandbox_extensions.extended_write_enabled).

        Mirrors S104 isolation pattern: per-agent profile takes precedence,
        falls back to global dpc_agent block, defaults to False.
        """
        val = self._get_profile_or_global(
            profile_name, 'sandbox_extensions', 'extended_write_enabled', default=False
        )
        return bool(val)

    def get_extended_read_enabled(self, profile_name: Optional[str] = None) -> bool:
        """Per-agent extended path read gate. Defaults to True (read is permissive)."""
        val = self._get_profile_or_global(
            profile_name, 'sandbox_extensions', 'extended_read_enabled', default=True
        )
        return bool(val)

    def get_agent_enabled(self, profile_name: Optional[str] = None) -> bool:
        """Per-agent enabled flag with global fallback.

        Mirrors S110 isolation pattern: per-agent profile takes precedence,
        falls back to global dpc_agent block.
        """
        val = self._get_profile_or_global(
            profile_name, 'enabled', default=True
        )
        return bool(val)

    def get_sandbox_read_only_paths(self, profile_name: Optional[str] = None) -> List[str]:
        """Per-agent sandbox read-only paths with global fallback.

        Per-agent profile sandbox_extensions.read_only takes precedence, falls back
        to the parsed global self.sandbox_read_only_paths.
        """
        val = self._get_profile_or_global(
            profile_name, 'sandbox_extensions', 'read_only', default=None
        )
        if val is None:
            return list(self.sandbox_read_only_paths)
        return [self._normalize_path(p) for p in val if p]

    def get_sandbox_read_write_paths(self, profile_name: Optional[str] = None) -> List[str]:
        """Per-agent sandbox read-write paths with global fallback."""
        val = self._get_profile_or_global(
            profile_name, 'sandbox_extensions', 'read_write', default=None
        )
        if val is None:
            return list(self.sandbox_read_write_paths)
        return [self._normalize_path(p) for p in val if p]

    def get_agent_tools_map(self, profile_name: Optional[str] = None) -> Dict[str, bool]:
        """Per-agent tools map with profile overrides merged onto global defaults.

        Returns the full Dict[str, bool] of tool -> enabled (unlike
        get_allowed_agent_tools_for_profile which returns the Set of enabled
        names). Used for transparency / capability sections that need to show
        the full set of tools and their state, not just the enabled ones.
        """
        merged = dict(self.dpc_agent_tools)
        if not profile_name:
            return merged
        profile = self.get_agent_profile_settings(profile_name)
        if not profile:
            return merged
        profile_tools = profile.get('tools', {})
        for tool_name, enabled in profile_tools.items():
            if _is_tool_key(tool_name):
                merged[tool_name] = bool(enabled)
        return merged

    def is_extended_path_allowed(self, path: str, require_write: bool = False,
                                 profile_name: Optional[str] = None) -> bool:
        """
        Check if a path is in the extended sandbox (outside ~/.dpc/agent/).

        Args:
            path: Path to check
            require_write: If True, check for write access; if False, read access is sufficient
            profile_name: Per-agent profile key; when set, per-agent sandbox_extensions are used

        Returns:
            True if the path is allowed for the requested access level
        """
        def _deny(reason: str) -> bool:
            if not _SUPPRESS_EXTENDED_PATH_DENIAL_LOG.get():
                from .action_ledger import record_and_log

                record_and_log(
                    logger,
                    level=logging.WARNING,
                    who=profile_name or "default",
                    surface="firewall",
                    action="extended_path_access",
                    target=str(path),
                    outcome="denied",
                    agent_id=profile_name if profile_name and profile_name != "default" else None,
                    reason=reason,
                    meta={"require_write": bool(require_write)},
                )
            return False

        if not self.dpc_agent_enabled:
            return _deny("dpc_agent_disabled")

        try:
            normalized = str(Path(path).expanduser().resolve())
        except Exception:
            return _deny("invalid_path")

        # Resolve sandbox paths: per-agent profile overrides global
        if profile_name:
            sandbox = self._get_profile_or_global(profile_name, 'sandbox_extensions', default={})
            rw_paths = [self._normalize_path(p) for p in sandbox.get('read_write', []) if p]
            ro_paths = [self._normalize_path(p) for p in sandbox.get('read_only', []) if p]
        else:
            rw_paths = self.sandbox_read_write_paths
            ro_paths = self.sandbox_read_only_paths

        # Check read_write paths first (they also allow read)
        for allowed_path in rw_paths:
            prefix = allowed_path.rstrip(os.sep).rstrip("/")
            if allowed_path and (
                normalized == allowed_path
                or normalized.startswith(prefix + os.sep)
                or normalized.startswith(prefix + "/")
            ):
                return True

        # If write is required, read_only paths are not sufficient
        if require_write:
            return _deny("write_on_read_only_path")

        # Check read_only paths
        for allowed_path in ro_paths:
            prefix = allowed_path.rstrip(os.sep).rstrip("/")
            if allowed_path and (
                normalized == allowed_path
                or normalized.startswith(prefix + os.sep)
                or normalized.startswith(prefix + "/")
            ):
                return True

        return _deny("path_not_in_extended_sandbox")

    def get_extended_paths(self, profile_name: Optional[str] = None) -> Dict[str, List[str]]:
        """Get all extended sandbox paths, optionally scoped to a per-agent profile."""
        if profile_name:
            sandbox = self._get_profile_or_global(profile_name, 'sandbox_extensions', default={})
            return {
                'read_only': [self._normalize_path(p) for p in sandbox.get('read_only', []) if p],
                'read_write': [self._normalize_path(p) for p in sandbox.get('read_write', []) if p],
            }
        return {
            'read_only': self.sandbox_read_only_paths,
            'read_write': self.sandbox_read_write_paths,
        }

    def can_agent_access_context(self, context_type: str,
                                  profile_name: Optional[str] = None) -> bool:
        """
        Check if the DPC agent can access a specific context type.

        Args:
            context_type: Type of context ('personal', 'device', 'knowledge')
            profile_name: Per-agent profile key; when set, per-agent settings override global

        Returns:
            True if agent can access this context type
        """
        if not self.dpc_agent_enabled:
            return False

        if profile_name is None:
            logger.warning("can_agent_access_context('%s') called without profile_name — using global config", context_type)

        if context_type == 'personal':
            return bool(self._get_profile_or_global(
                profile_name, 'personal_context_access',
                default=self.dpc_agent_personal_context_access))
        elif context_type == 'device':
            return bool(self._get_profile_or_global(
                profile_name, 'device_context_access',
                default=self.dpc_agent_device_context_access))
        elif context_type == 'knowledge':
            return bool(self._get_profile_or_global(
                profile_name, 'human_knowledge_access',
                default=self.dpc_agent_human_knowledge_access))

        return False

    def get_agent_skill_permission(self, operation: str,
                                    profile_name: Optional[str] = None) -> bool:
        """
        Check if agent has permission for a skill self-modification operation.

        Args:
            operation: One of: 'self_modify', 'create_new', 'rewrite_existing',
                       'accept_peer_skills', 'auto_announce_to_dht'
            profile_name: Per-agent profile key; when set, per-agent skills settings are used

        Returns:
            True if permitted, False otherwise (defaults to False = safe)
        """
        if not self.dpc_agent_enabled:
            return False
        global_skills = self.rules.get('dpc_agent', {}).get('skills', {})
        global_val = bool(global_skills.get(operation, False))
        if profile_name:
            profile = self.rules.get('agent_profiles', {}).get(profile_name)
            if profile is not None:
                skills = profile.get('skills', {})
                if operation in skills:
                    return bool(skills[operation])
        return global_val

    def get_allowed_agent_tools(self) -> set:
        """
        Get the set of tools the agent is allowed to use.

        Returns:
            Set of allowed tool names based on firewall configuration
        """
        if not self.dpc_agent_enabled:
            return set()

        allowed = set()

        # Add tools that are enabled in configuration
        for tool_name, is_enabled in self.dpc_agent_tools.items():
            if is_enabled:
                allowed.add(tool_name)

        # get_dpc_context serves both personal and device and checks each
        # switch itself; drop it only when both are off (2026-09-18: it is now
        # the only way an agent sees either context).
        if not (self.dpc_agent_personal_context_access
                or self.dpc_agent_device_context_access):
            allowed.discard('get_dpc_context')

        # Override: import_skill_from_agent requires accept_peer_skills
        if not self.get_agent_skill_permission('accept_peer_skills'):
            allowed.discard('import_skill_from_agent')

        return allowed

    def get_browser_headed(self, agent_id: str) -> bool:
        """ADR-029 Task 002 — return the agent's `browser.headed` toggle.

        Default `True` (visible Firefox window) for desktop deployment;
        `False` opt-in for server / CI where no display is available."""
        value = self._get_profile_or_global(
            agent_id, 'browser', 'headed', default=True
        )
        return bool(value)

    def list_agent_profiles(self) -> List[str]:
        """
        List available agent permission profiles.

        Returns:
            List of profile names (e.g., ['default', 'coding_assistant', 'restricted'])
        """
        return list(self.rules.get('agent_profiles', {}).keys())

    def get_agent_profile_settings(self, profile_name: str) -> Optional[Dict[str, Any]]:
        """
        Get settings for a specific agent profile.

        Args:
            profile_name: Name of the profile to load

        Returns:
            Dict with profile settings, or None if profile not found
        """
        profiles = self.rules.get('agent_profiles', {})
        if profile_name in profiles:
            return profiles[profile_name].copy()
        return None

    def get_agent_permissions_summary(self, agent_id: Optional[str] = "agent_001") -> Dict[str, Any]:
        """
        Get a complete permissions summary for an agent — for UI transparency.

        Every field is read the way enforcement reads it for this profile: the
        profile's own value, else the global dpc_agent block. An empty id or
        "default" is the node's default profile (the global block itself): it has
        no agent folder, so agent_root is None.

        Args:
            agent_id: Agent identifier (e.g. "agent_001"), or ""/"default" for the node default

        Returns:
            Dict with scope, sandbox_paths, tools, capabilities, and archive_access
        """
        is_default = not agent_id or agent_id == "default"
        profile = None if is_default else agent_id
        # The node's master switch comes first, as in the agent's own tool check and the
        # sandbox check: off, no agent gets a tool or a path, whatever its profile says.
        node_off = not self.dpc_agent_enabled

        if node_off:
            allowed_tools: Set[str] = set()
        elif profile is None:
            allowed_tools = self.get_allowed_agent_tools()
        else:
            allowed_tools = self.get_allowed_agent_tools_for_profile(profile)

        # Categorize tools
        from .dpc_agent.tools.registry import CORE_TOOL_NAMES, RESTRICTED_TOOL_NAMES
        core_enabled = sorted(allowed_tools & CORE_TOOL_NAMES)
        restricted_enabled = sorted(allowed_tools & RESTRICTED_TOOL_NAMES)
        other_enabled = sorted(allowed_tools - CORE_TOOL_NAMES - RESTRICTED_TOOL_NAMES)

        # The paths the sandbox check itself uses (is_extended_path_allowed).
        ext = {"read_only": [], "read_write": []} if node_off else self.get_extended_paths(profile_name=profile)

        def _ctx(context_type: str) -> bool:
            # The check enforcement runs; the node default is asked as the global block,
            # without can_agent_access_context's missing-profile warning.
            if node_off:
                return False
            if profile is None:
                return {
                    "personal": self.dpc_agent_personal_context_access,
                    "device": self.dpc_agent_device_context_access,
                    "knowledge": self.dpc_agent_human_knowledge_access,
                }[context_type]
            return self.can_agent_access_context(context_type, profile_name=profile) if profile else False

        from dpc_protocol.paths import dpc_home
        return {
            "agent_id": "default" if is_default else agent_id,
            "scope": "node_default" if is_default else "agent",
            "enabled": (not node_off) and (is_default or self.get_agent_enabled(profile)),
            # Why nothing is open, in the sandbox check's own word; None when the node is on.
            "reason": "dpc_agent_disabled" if node_off else None,
            "sandbox_paths": {
                "agent_root": None if is_default else str(dpc_home() / "agents" / agent_id),
                "read_only": ext["read_only"],
                "read_write": ext["read_write"],
                "extended_read_enabled": self.get_extended_read_enabled(profile),
                "extended_write_enabled": self.get_extended_write_enabled(profile),
            },
            "tools": {
                "core_enabled": core_enabled,
                "core_total": len(CORE_TOOL_NAMES),
                "restricted_enabled": restricted_enabled,
                "other_enabled": other_enabled,
            },
            "capabilities": {
                "personal_context_access": _ctx("personal"),
                "device_context_access": _ctx("device"),
                "human_knowledge_access": _ctx("knowledge"),
            },
            # read_session_archive is a core tool: open exactly when the tool set holds it.
            "archive_access": "read_session_archive" in allowed_tools,
        }

    def get_allowed_agent_tools_for_profile(self, profile_name: str) -> Set[str]:
        """
        Get allowed tools for a specific agent profile.

        Uses global dpc_agent tools as the baseline, then applies per-profile overrides.
        Also enforces per-profile human_knowledge_access, personal_context_access, and skills
        overrides (same logic as get_allowed_agent_tools() but scoped to the profile).

        Args:
            profile_name: Agent profile key (typically agent_id)

        Returns:
            Set of allowed tool names based on per-agent profile configuration
        """
        profile = self.get_agent_profile_settings(profile_name)
        if not profile:
            # No per-agent profile — fall back to global settings
            return self.get_allowed_agent_tools()

        if not profile.get('enabled', self.dpc_agent_enabled):
            return set()

        # Start from global tool defaults, then override with per-profile values
        profile_tools = profile.get('tools', {})
        allowed = set()
        for tool_name, global_enabled in self.dpc_agent_tools.items():
            if bool(profile_tools.get(tool_name, global_enabled)):
                allowed.add(tool_name)
        for tool_name, enabled in profile_tools.items():
            if _is_tool_key(tool_name) and bool(enabled):
                allowed.add(tool_name)

        # Per-profile overrides mirroring get_allowed_agent_tools()
        # 2026-09-18: ask the check get_dpc_context itself runs, so an explicit
        # null in the profile falls back to global here exactly as it does there.
        if not (self.can_agent_access_context('personal', profile_name=profile_name)
                or self.can_agent_access_context('device', profile_name=profile_name)):
            allowed.discard('get_dpc_context')

        profile_skills = profile.get('skills', {})
        accept_peer = profile_skills.get(
            'accept_peer_skills',
            bool(self.rules.get('dpc_agent', {}).get('skills', {}).get('accept_peer_skills', False))
        )
        if not accept_peer:
            allowed.discard('import_skill_from_agent')

        return allowed

    def create_agent_profile(self, profile_name: str, copy_from_global: bool = True) -> bool:
        """
        Create a new agent profile with default settings.

        Args:
            profile_name: Name for the new profile (typically agent_id)
            copy_from_global: If True, copy settings from dpc_agent; otherwise use safe defaults

        Returns:
            True if profile was created, False if it already exists
        """
        import json

        # Check if profile already exists
        if 'agent_profiles' not in self.rules:
            self.rules['agent_profiles'] = {}
        if profile_name in self.rules['agent_profiles']:
            return False  # Already exists

        if copy_from_global and 'dpc_agent' in self.rules:
            # Copy from global dpc_agent settings
            import copy
            profile = copy.deepcopy(self.rules['dpc_agent'])
            # The node's own node group stays the node's: the new agent takes it, not pins it.
            if isinstance(profile, dict) and isinstance(profile.get('memory'), dict):
                profile['memory'].pop('own_node_group', None)
            self.rules['agent_profiles'][profile_name] = profile
        else:
            # Create with safe defaults
            self.rules['agent_profiles'][profile_name] = {
                'enabled': True,
                'personal_context_access': False,
                'device_context_access': False,
                'human_knowledge_access': False,
                'tools': {
                    'read_file': True,
                    'write_file': False,
                    'list_dir': True,
                    'repo_delete': False,
                    'update_scratchpad': True,
                    'browse_page': True,
                    'search_web': True,
                    'search_files': True,
                    'search_in_file': True,
                },
            }

        # Save to file
        rules_text = json.dumps(self.rules, indent=2)
        self.access_file_path.write_text(rules_text)
        logger.info("Created agent profile: %s", profile_name)
        return True

    def delete_agent_profile(self, profile_name: str) -> bool:
        """Remove the rules of an agent that was deleted. Returns False if there were none."""
        if profile_name not in (self.rules.get('agent_profiles') or {}):
            return False
        del self.rules['agent_profiles'][profile_name]
        self.access_file_path.write_text(json.dumps(self.rules, indent=2))
        logger.info("Deleted agent profile: %s", profile_name)
        return True

    def _ensure_file_exists(self):
        """Creates a default, secure privacy_rules.json file if one doesn't exist."""
        if not self.access_file_path.exists():
            logger.warning("Access control file not found at %s - creating a default, secure template", self.access_file_path)

            self.access_file_path.parent.mkdir(parents=True, exist_ok=True)

            # Default privacy_rules.json template
            # IMPORTANT: If you add new sections here that need to be displayed in the UI,
            # follow the pattern established for 'ai_scopes':
            # 1. Add event broadcast in save_firewall_rules() (service.py) - already exists as 'firewall_rules_updated'
            # 2. Create a writable store in coreService.ts (e.g., export const firewallRulesUpdated)
            # 3. Add event handler in coreService.ts message listener to update the store
            # 4. In UI component (+page.svelte or other), create load function with guard flag
            # 5. Add reactive statement to reload data when $firewallRulesUpdated changes
            # This ensures UI stays in sync with privacy_rules.json without requiring page refresh.
            # Example: AI scopes dropdown reloads immediately after user saves firewall rules.
            default_rules = {
                "_comment": "D-PC Access Control File - This file controls who can access your context data and compute resources. By default, all access is denied. Replace example node IDs (dpc-node-alice-123, etc.) with actual node IDs from your peers.",
                "hub": {
                    "_comment": "What the Hub can see for peer discovery (minimal by default)",
                    "personal.json:profile.name": "allow",
                    "personal.json:profile.description": "allow"
                },
                "node_groups": {
                    "_comment": "Define which nodes belong to which groups. Add your peers' node IDs here (copy from their URI or HELLO handshake).",
                    "friends": [],
                    "colleagues": [],
                    "family": []
                },
                # Node ids refused outright: no connection either way, wins over
                # every allow below. Changed by Block / Unblock (block_peer,
                # unblock_peer), not by hand.
                "blocked_nodes": [],
                # Extract Knowledge targets the owner chose "don't ask again" for;
                # written by the question's checkbox, removed in the editor.
                "knowledge_extraction": {"send_without_asking": []},
                "file_groups": {
                    "_comment": "Define aliases for groups of context files (supports wildcards)",
                    "work": ["work_*.json", "projects.json"],
                    "personal": ["personal.json", "hobbies.json"]
                },
                "compute": {
                    "_comment": "Inference sharing settings - Share this node's models with peers (its peer door and its own aliases on the loopback gateway). Asking a peer for inference does not need it. With enabled false neither door serves this node's own aliases, whatever serving_local and serving_vendor name, while a peer's remote:<node_id>:<alias> stays callable on the gateway; the gateway also needs [gateway] enabled = true in config.ini, so this node's own aliases are served only when both are on. Peers' prompts arrive on this machine in plaintext when served, and this application shows, stores and logs none of them (ADR-041 D7, amendment 2026-09-14).",
                    "enabled": False,
                    "allow_groups": [],
                    "allow_nodes": [],
                    "_allowed_models": "Empty = every model. Since the host designates serving_alias, this list can only refuse a peer that names a model; it never chooses one. A non-empty list that does not contain the serving alias's own model makes this node advertise nothing and refuse everything.",
                    "allowed_models": [],
                    "_serving_alias": "The local alias a peer request naming none is served from; it must be one of serving_local, and null means the first entry. What this node serves is serving_local (aliases on this machine; every one of them is served to peers) and serving_vendor (paid APIs, each needing a daily ceiling in vendor_quotas, in the currency that vendor bills in). Empty = share nothing (the opposite of allowed_models, where empty = all). Alone, without serving_local, it is read as serving_local = [it].",
                    "serving_alias": None,
                    "_currency": "Default ISO 4217 code of the unit the tariff below is priced in, e.g. \"USD\" or \"RUB\": every local alias, and a vendor alias whose provider names no billing currency. A vendor alias defaults to the currency its provider bills in. Null with no other unit = no tariff declared: every call served on that alias is a gift.",
                    "currency": None,
                    "_tariff_currency": "Per alias, the ISO 4217 code its tariff is in, over the provider's currency and the default above: {\"alias\": \"RUB\"}.",
                    "tariff_currency": {},
                    "_serving_tariff": "Rates per 1M input / output tokens, in currency, dated per alias: {\"alias\": [{\"from\": \"2026-09-01\", \"in\": 20, \"out\": 60}]}. The newest entry on or before the call's day (UTC) applies; an alias with no entry is a gift.",
                    "serving_tariff": {},
                    "_free_nodes": "Peers among allow_nodes / allow_groups who get the tariff at zero. Each entry must also be in the matching allow list: these lists distinguish, they do not admit.",
                    "free_nodes": [],
                    "free_groups": []
                },
                "transcription": {
                    "_comment": "Transcription sharing settings - Allow peers to use your Whisper model for voice transcription",
                    "enabled": False,
                    "allow_groups": [],
                    "allow_nodes": [],
                    "allowed_models": ["openai/whisper-large-v3-turbo"],
                    "_send_to": "The other direction: peers this node may send its OWN audio to when local transcription fails. Empty = never, and an automatic fallback is the only thing that reads these — a peer chosen by hand as 'remote:node:alias' is consent in itself and bypasses them.",
                    "send_to_nodes": [],
                    "send_to_groups": []
                },
                "music": {
                    "_comment": "Music sharing settings (ADR-054) - Let peers run music steps on this node's engines. The allow-lists are the consent; blocked_nodes wins over them. Peers see only the steps listed in steps, never a path, port or who holds the GPU.",
                    "enabled": False,
                    "allow_groups": [],
                    "allow_nodes": [],
                    "_steps": "The steps shared, from: acestep.generate, acestep.cover, acestep.repaint, yue2.synth, yue2.transcribe, yue2.tokenize, describe, judge. Empty = none.",
                    "steps": [],
                    "_adapters": "YuE2 adapter names shared with peers. Empty = none; voice adapters are for local listening only and stay unshared unless named here.",
                    "adapters": [],
                    "_peer_wait_s": "The longest one admitted call of a peer may run on this node, in seconds.",
                    "peer_wait_s": MUSIC_PEER_WAIT_S_DEFAULT
                },
                "nodes": {
                    "_comment": "Per-node access rules - Most specific, overrides group rules. Add entries like: \"dpc-node-xxxx\": {\"personal.json:profile.*\": \"allow\"}"
                },
                # No group gets knowledge or the whole personal.json by default:
                # knowledge is shared topic by topic (personal.json:knowledge.<topic>),
                # and a topic named here would not exist in a new user's context.
                "groups": {
                    "_comment": "Per-group access rules - Applied to all nodes in the group. Knowledge is shared topic by topic: \"personal.json:knowledge.<topic>\": \"allow\"",
                    "friends": {
                        "personal.json:profile.*": "allow"
                    },
                    "colleagues": {
                        "personal.json:profile.name": "allow",
                        "personal.json:profile.description": "allow"
                    },
                    "family": {
                        "personal.json:profile.*": "allow"
                    }
                },
                "ai_scopes": {
                    "_comment": "AI Scope Filtering - Control what your LOCAL AI can access. NEW in v0.12.1: Field-level filtering for device_context.json",
                    "_examples": "Supports file groups (@work) and field-level filtering (device_context.json:hardware.gpu.*)",
                    "work": {
                        "_comment": "Work mode - Work files + hardware specs",
                        "@work:*": "allow",
                        "device_context.json:hardware.gpu.*": "allow",
                        "device_context.json:software.dev_tools.*": "allow"
                    },
                    "personal": {
                        "_comment": "Personal mode - Personal files, hide GPU specs",
                        "@personal:*": "allow",
                        "@work:*": "deny",
                        "device_context.json:hardware.gpu.*": "deny",
                        "device_context.json:software.os.*": "allow"
                    },
                    "basic": {
                        "_comment": "Basic mode - Profile only, no hardware",
                        "personal.json:profile.name": "allow",
                        "personal.json:profile.description": "allow",
                        "device_context.json:hardware.*": "deny",
                        "device_context.json:software.os.*": "allow"
                    }
                },
                "device_sharing": {
                    "_comment": "Device context sharing rules - Control what hardware/software info peers can see",
                    "colleagues": {
                        "device_context.json:software.os.*": "allow",
                        "device_context.json:software.dev_tools.*": "allow"
                    },
                    "friends": {
                        "device_context.json:hardware.gpu.*": "allow",
                        "device_context.json:hardware.cpu.*": "allow",
                        "device_context.json:software.*": "allow"
                    }
                },
                "notifications": {
                    "_comment": "Desktop notification settings - When to show system notifications (app in background)",
                    "enabled": True,
                    "events": {
                        "new_message": True,
                        "file_offer": True,
                        "file_complete": True,
                        "file_cancelled": True,
                        "knowledge_proposal": True,
                        "knowledge_result": True,
                        "session_proposal": True,
                        "session_result": True,
                        "connection_status": False
                    }
                },
                "dpc_agent": {
                    "_comment": "DPC Agent permissions - Control what the embedded AI agent can access. Tools dict is populated automatically from the ToolEntry registry on first load (see _seed_missing_tools_into_rules) — single source of truth is ToolEntry.default_enabled per registration.",
                    "enabled": True,
                    "personal_context_access": False,
                    "device_context_access": False,
                    "human_knowledge_access": False,
                    "tools": {}
                },
                "file_transfer": {
                    "_comment": "File transfer permissions (v0.11.0+). Order: node entry, then the sender's first group with an entry, then proved_connection (a peer on a direct TLS connection, whose key it proved: not an acquaintance; allow, ask or deny, ask by default), else the user is asked.",
                    FILE_TRANSFER_PROVED_CONNECTION_KEY: deepcopy(FILE_TRANSFER_PROVED_CONNECTION_DEFAULT),
                    "groups": {
                        "friends": {
                            "file_transfer.allow": "allow",
                            "file_transfer.max_size_mb": 100,
                            "file_transfer.allowed_mime_types": ["*"]
                        },
                        "colleagues": {
                            "file_transfer.allow": "allow",
                            "file_transfer.max_size_mb": 50,
                            "file_transfer.allowed_mime_types": ["image/*", "application/pdf", "text/*"]
                        }
                    },
                    "nodes": {
                        "dpc-node-example-abc123": {
                            "file_transfer.allow": "allow",
                            "file_transfer.max_size_mb": 500,
                            "file_transfer.allowed_mime_types": ["*"]
                        }
                    }
                },
                "image_transfer": {
                    "_comment": "Screenshot/image transfer settings (P2P clipboard paste). Controls auto-accept behavior, size limits, and storage for pasted images.",
                    "auto_accept_threshold_mb": 25,
                    "allowed_sources": ["clipboard", "file", "camera"],
                    "max_size_mb": 100,
                    # On by default: with false the chat showed no preview of a
                    # screenshot (Mike's call, 2026-10-25); an explicit false stays.
                    "save_screenshots_to_disk": True
                }
            }

            self.access_file_path.write_text(json.dumps(default_rules, indent=2))
            logger.info("Default access control file created at %s", self.access_file_path)

    def _get_rule_for_resource(self, section_type: str, section_key: str, resource_path: str) -> str | None:
        """
        Finds the most specific rule for a given resource in a section,
        handling file groups and wildcards correctly.

        Args:
            section_type: Type of section ('hub', 'nodes', 'groups', 'ai_scopes', 'device_sharing')
            section_key: Key within the section (e.g., node_id, group_name, or empty for hub)
            resource_path: Resource path to check (e.g., "personal.json:profile.name")
        """
        # Get the rules dict for this section
        if section_type == 'hub':
            section_rules = self.rules.get('hub', {})
        elif section_type == 'nodes':
            section_rules = self.rules.get('nodes', {}).get(section_key, {})
        elif section_type == 'groups':
            section_rules = self.rules.get('groups', {}).get(section_key, {})
        elif section_type == 'ai_scopes':
            section_rules = self.rules.get('ai_scopes', {}).get(section_key, {})
        elif section_type == 'device_sharing':
            section_rules = self.rules.get('device_sharing', {}).get(section_key, {})
        else:
            return None

        if not section_rules:
            return None

        parts = resource_path.split(':', 1)
        if len(parts) != 2:
            return None  # Invalid resource path format

        target_filename, target_json_path = parts

        best_match_rule = None
        best_match_specificity = -1

        for pattern, value in section_rules.items():
            # Skip comment fields
            if pattern.startswith('_'):
                continue

            pattern_parts = pattern.split(':', 1)
            if len(pattern_parts) != 2:
                continue

            file_pattern, path_pattern = pattern_parts

            # 1. Check if the file pattern matches
            file_matched = False
            if file_pattern.startswith('@'):
                group_name = file_pattern[1:]
                if group_name in self.file_groups:
                    for group_file_pattern in self.file_groups[group_name]:
                        if fnmatch.fnmatch(target_filename, group_file_pattern):
                            file_matched = True
                            break
            elif fnmatch.fnmatch(target_filename, file_pattern):
                file_matched = True

            if not file_matched:
                continue

            # 2. Check if the path pattern matches and find the most specific one
            if fnmatch.fnmatch(target_json_path, path_pattern):
                # Calculate specificity: longer pattern without wildcards is more specific
                specificity = len(path_pattern.replace('*', ''))
                if specificity > best_match_specificity:
                    best_match_specificity = specificity
                    best_match_rule = value

        return best_match_rule

    def _get_groups_for_node(self, node_id: str) -> List[str]:
        """
        Returns a list of group names that the given node_id belongs to.
        """
        groups = []
        for group_name, node_list in self.node_groups.items():
            # Skip comment fields
            if group_name.startswith('_'):
                continue
            if node_id in node_list:
                groups.append(group_name)
        return groups

    def can_access(self, requester_identity: str, resource_path: str) -> bool:
        """
        Checks if a requester has access to a specific resource path.
        The order of precedence is: Node > Group > Hub / AI Scope / Device Sharing > Default (deny).
        """
        # 1. Check for a specific node rule
        if requester_identity.startswith('dpc-node-'):
            rule = self._get_rule_for_resource('nodes', requester_identity, resource_path)
            if rule:
                return rule.lower() == 'allow'

        # 2. Check for group rules (deny-wins: if any group denies, access is denied)
        # Get all groups this node belongs to
        if requester_identity.startswith('dpc-node-'):
            groups = self._get_groups_for_node(requester_identity)
            group_rules = [
                self._get_rule_for_resource('groups', gn, resource_path)
                for gn in groups
            ]
            group_rules = [r.lower() for r in group_rules if r]
            if 'deny' in group_rules:
                return False
            if 'allow' in group_rules:
                return True

        # 3. Check for hub rule
        if requester_identity == "hub":
            rule = self._get_rule_for_resource('hub', '', resource_path)
            if rule:
                return rule.lower() == 'allow'

        # 4. Check for AI scope rule
        if requester_identity.startswith("ai_scope:"):
            scope_name = requester_identity[9:]  # Remove "ai_scope:" prefix
            rule = self._get_rule_for_resource('ai_scopes', scope_name, resource_path)
            if rule:
                return rule.lower() == 'allow'

        # 5. Check for device sharing rule
        if requester_identity.startswith("device_sharing:"):
            sharing_scope = requester_identity[15:]  # Remove "device_sharing:" prefix
            rule = self._get_rule_for_resource('device_sharing', sharing_scope, resource_path)
            if rule:
                return rule.lower() == 'allow'

        # 6. Default to deny if no specific allow rule is found
        return False

    def filter_context_for_peer(self, context: PersonalContext, peer_id: str, query: str = None) -> PersonalContext:
        """
        Filters a PersonalContext based on firewall rules for a specific peer.
        Returns a new PersonalContext with only allowed fields.

        Args:
            context: The full PersonalContext to filter
            peer_id: The node_id of the requesting peer
            query: Optional query string (for context-aware filtering)

        Returns:
            Filtered PersonalContext with only allowed fields
        """
        from dataclasses import fields

        # Create a filtered copy by checking each field
        filtered_kwargs = {}

        # Check each field against firewall rules
        for field in fields(context):
            field_name = field.name
            field_value = getattr(context, field_name)

            # Skip if field is None or empty
            if field_value is None:
                filtered_kwargs[field_name] = None
                continue

            # Check if peer can access this field
            resource_path = f"personal.json:{field_name}"

            # Check for specific rule first (node > group)
            specific_rule = None
            # Try node-specific rule
            if peer_id.startswith('dpc-node-'):
                specific_rule = self._get_rule_for_resource('nodes', peer_id, resource_path)
                # Try group rules if no node rule (deny-wins across groups)
                if not specific_rule:
                    groups = self._get_groups_for_node(peer_id)
                    group_rules = [
                        self._get_rule_for_resource('groups', gn, resource_path)
                        for gn in groups
                    ]
                    group_rules = [r.lower() for r in group_rules if r]
                    if 'deny' in group_rules:
                        specific_rule = 'deny'
                    elif 'allow' in group_rules:
                        specific_rule = 'allow'

            # If there's a specific rule (allow or deny), use it - don't fall back to wildcard
            if specific_rule:
                if specific_rule.lower() == 'allow':
                    filtered_kwargs[field_name] = deepcopy(field_value)
                else:
                    # Specific deny - set to None or empty value
                    if isinstance(field_value, list):
                        filtered_kwargs[field_name] = []
                    elif isinstance(field_value, dict):
                        filtered_kwargs[field_name] = {}
                    else:
                        filtered_kwargs[field_name] = None
            else:
                # No specific rule - check for wildcard access
                wildcard_path = "personal.json:*"
                if self.can_access(peer_id, wildcard_path):
                    filtered_kwargs[field_name] = deepcopy(field_value)
                else:
                    # No access - set to None or empty value
                    if isinstance(field_value, list):
                        filtered_kwargs[field_name] = []
                    elif isinstance(field_value, dict):
                        filtered_kwargs[field_name] = {}
                    else:
                        filtered_kwargs[field_name] = None

        # Create new PersonalContext from filtered fields
        # This preserves the original dataclass instances (InstructionBlock, etc.)
        return PersonalContext(**filtered_kwargs)

    def filter_personal_context_for_ai_scope(self, context: 'PersonalContext', scope_name: str) -> 'PersonalContext':
        """
        Filters personal context based on AI scope rules, removing fields that the AI scope cannot access.

        Args:
            context: The PersonalContext object to filter
            scope_name: The AI scope name (e.g., "work", "personal")

        Returns:
            Filtered PersonalContext with only allowed fields
        """
        from dataclasses import fields

        # Build the requester identity for AI scope
        requester_identity = f"ai_scope:{scope_name}"

        # Create a filtered copy by checking each field
        filtered_kwargs = {}

        # Check each field against firewall rules
        for field in fields(context):
            field_name = field.name
            field_value = getattr(context, field_name)

            # Skip if field is None or empty
            if field_value is None:
                filtered_kwargs[field_name] = None
                continue

            # Check if AI scope can access this field
            resource_path = f"personal.json:{field_name}"

            # Get the specific rule first (if it exists)
            specific_rule = self._get_rule_for_resource('ai_scopes', scope_name, resource_path)

            # If there's a specific rule (allow or deny), use it - don't fall back to wildcard
            if specific_rule:
                if specific_rule.lower() == 'allow':
                    filtered_kwargs[field_name] = deepcopy(field_value)
                else:
                    # Specific deny - set to None or empty value
                    if isinstance(field_value, list):
                        filtered_kwargs[field_name] = []
                    elif isinstance(field_value, dict):
                        filtered_kwargs[field_name] = {}
                    else:
                        filtered_kwargs[field_name] = None
            else:
                # No specific rule - check for wildcard access
                wildcard_path = "personal.json:*"
                if self.can_access(requester_identity, wildcard_path):
                    filtered_kwargs[field_name] = deepcopy(field_value)
                else:
                    # No access - set to None or empty value
                    if isinstance(field_value, list):
                        filtered_kwargs[field_name] = []
                    elif isinstance(field_value, dict):
                        filtered_kwargs[field_name] = {}
                    else:
                        filtered_kwargs[field_name] = None

        # Create new PersonalContext from filtered fields
        # This preserves the original dataclass instances (InstructionBlock, etc.)
        return PersonalContext(**filtered_kwargs)

    def filter_device_context_for_ai_scope(self, device_context: Dict, scope_name: str) -> Dict:
        """
        Filters device context based on AI scope rules, removing fields that the AI scope cannot access.

        Args:
            device_context: The device context dict to filter
            scope_name: The AI scope name (e.g., "work", "personal")

        Returns:
            Filtered device context dict with only allowed fields
        """
        def filter_nested_dict(data: Dict, path_prefix: str) -> Dict:
            """Recursively filter nested dict based on AI scope rules."""
            if not isinstance(data, dict):
                return data

            filtered = {}
            for key, value in data.items():
                current_path = f"{path_prefix}.{key}" if path_prefix else key
                resource_path = f"device_context.json:{current_path}"

                # Build the requester identity for AI scope
                requester_identity = f"ai_scope:{scope_name}"

                # Check for specific rule first
                specific_rule = self._get_rule_for_resource('ai_scopes', scope_name, resource_path)

                # If there's a specific rule, use it - don't fall back to wildcard
                if specific_rule:
                    logger.debug(f"AI Scope filter: Specific rule for {resource_path}: {specific_rule}")
                    if specific_rule.lower() == 'allow':
                        if isinstance(value, dict):
                            # Allow access - but still recursively filter in case there are deny rules below
                            filtered[key] = filter_nested_dict(value, current_path)
                            # If nothing was allowed in the subtree, use the whole value
                            if not filtered[key] and value:
                                filtered[key] = deepcopy(value)
                        else:
                            # Leaf node - allow access
                            filtered[key] = deepcopy(value)
                    # else: specific deny - don't include this key
                else:
                    # No specific rule - check for wildcard access
                    wildcard_path = f"device_context.json:{current_path}.*"
                    has_wildcard_access = self.can_access(requester_identity, wildcard_path)
                    logger.debug(f"AI Scope filter: Checking wildcard {wildcard_path}: {has_wildcard_access}")
                    if has_wildcard_access:
                        if isinstance(value, dict):
                            # Has wildcard access - include the whole subtree
                            filtered[key] = deepcopy(value)
                        else:
                            filtered[key] = deepcopy(value)
                    elif isinstance(value, dict):
                        # No direct access, but might have access to nested fields
                        nested_filtered = filter_nested_dict(value, current_path)
                        if nested_filtered:  # Only include if not empty
                            filtered[key] = nested_filtered

            return filtered

        # Start filtering from root level
        return filter_nested_dict(device_context, "")

    def can_request_inference(self, requester_node_id: str, model: str = None,
                              provider: str = None) -> bool:
        """
        Checks if a peer can request remote inference on this node.

        Args:
            requester_node_id: The node_id of the requesting peer
            model: Optional model name to check if allowed
            provider: Optional provider alias the peer named. Only an alias
                this node lists in `compute.serving_local` or
                `compute.serving_vendor` is accepted; anything else is
                refused, including when no model is given. Whether a listed
                alias may actually run — its class, its ceiling, its rate —
                is the door's next question, not this one.

        Returns:
            True if the peer can request inference (and use the specified model if provided)
        """
        # Check if compute sharing is enabled
        if not self.compute_enabled:
            return False

        # A peer may ask, but it does not choose what we run. Before D4-0 the
        # alias travelled straight from the wire to the router while this check
        # was handed only the model, so `provider: "deepseek_pro"` with no model
        # passed a check that had nothing to look at. Note this refuses the
        # named alias even when serving_local is empty — nothing designated,
        # nothing served. Since 2026-09-18 the owner may list any number of
        # local aliases and every one of them is served (Mike's call, ADR-041
        # amendment), so this is a membership test, not an equality one. Since
        # 2026-09-28 the vendor list is served too (Mike's call, ADR-041 D5
        # amendment): who may spend the owner's vendor key is the allow lists
        # below, and the ceiling, the rate and the class are the door's.
        served = list(self.compute_serving_local) + list(self.compute_serving_vendor)
        if provider is not None and provider not in served:
            logger.warning(
                "Compute denied for %s: named provider '%s' is in none of this node's served "
                "aliases (%s)",
                requester_node_id, provider,
                ", ".join(served) or "none",
            )
            return False

        # Check if requester is in allowed nodes list
        if requester_node_id in self.compute_allowed_nodes:
            # Node is explicitly allowed, check model if specified
            if model and self.compute_allowed_models:
                return model in self.compute_allowed_models
            return True

        # Check if requester is in any allowed group
        requester_groups = self._get_groups_for_node(requester_node_id)
        for group in requester_groups:
            if group in self.compute_allowed_groups:
                # Node is in an allowed group, check model if specified
                if model and self.compute_allowed_models:
                    return model in self.compute_allowed_models
                return True

        # Not authorized
        return False

    def describe_context_allow_rules(
        self, peer_id: str, resource_prefix: str = "personal.json"
    ) -> List[str]:
        """Return matching allow rules in `nodes`/`groups` for audit attribution."""
        matched: set[str] = set()

        def _collect(scope: str, scope_key: str, entries: Dict[str, Any]) -> None:
            if not isinstance(entries, dict):
                return
            for pattern, value in entries.items():
                if str(pattern).startswith("_"):
                    continue
                if not isinstance(value, str) or value.lower() != "allow":
                    continue
                parts = str(pattern).split(":", 1)
                if len(parts) != 2:
                    continue
                file_pattern = parts[0]
                file_matched = False
                if file_pattern.startswith("@"):
                    group_name = file_pattern[1:]
                    for gp in self.file_groups.get(group_name, ()):
                        if fnmatch.fnmatch(resource_prefix, gp):
                            file_matched = True
                            break
                elif fnmatch.fnmatch(resource_prefix, file_pattern):
                    file_matched = True
                if file_matched:
                    matched.add(f"{scope}:{scope_key}:{pattern}")

        node_entries = (self.rules.get("nodes") or {}).get(peer_id, {})
        _collect("node", peer_id, node_entries)
        for gn in self._get_groups_for_node(peer_id):
            group_entries = (self.rules.get("groups") or {}).get(gn, {})
            _collect("group", gn, group_entries)
        return sorted(matched)

    def describe_transcription_allow_rule(
        self, requester_node_id: str, model: Optional[str] = None
    ) -> Optional[str]:
        """Return the firewall rule name authorizing remote transcription, or None."""
        if not self.transcription_enabled:
            return None
        model_ok = not (model and self.transcription_allowed_models) or (
            model in self.transcription_allowed_models
        )
        if not model_ok:
            return None
        if requester_node_id in self.transcription_allowed_nodes:
            return "transcription.allowed_nodes"
        for group in self._get_groups_for_node(requester_node_id):
            if group in self.transcription_allowed_groups:
                return f"transcription.allowed_groups:{group}"
        return None

    def can_request_transcription(self, requester_node_id: str, model: str = None) -> bool:
        """
        Checks if a peer can request remote transcription on this node.

        Args:
            requester_node_id: The node_id of the requesting peer
            model: Optional model name to check if allowed

        Returns:
            True if the peer can request transcription (and use the specified model if provided)
        """
        # Check if transcription sharing is enabled
        if not self.transcription_enabled:
            return False

        # Check if requester is in allowed nodes list
        if requester_node_id in self.transcription_allowed_nodes:
            # Node is explicitly allowed, check model if specified
            if model and self.transcription_allowed_models:
                return model in self.transcription_allowed_models
            return True

        # Check if requester is in any allowed group
        requester_groups = self._get_groups_for_node(requester_node_id)
        for group in requester_groups:
            if group in self.transcription_allowed_groups:
                # Node is in an allowed group, check model if specified
                if model and self.transcription_allowed_models:
                    return model in self.transcription_allowed_models
                return True

        # Not authorized
        return False

    def can_request_music(self, requester_node_id: str, step: Optional[str] = None,
                          adapters: Iterable[str] = ()) -> bool:
        """May this peer run music on this node's engines (ADR-054 D2)?

        Without `step`: is the peer admitted at all (section on, node or group
        listed). With `step`: is that step shared too; with `adapters`: is every
        one of them shared. A blocked node is refused whatever the lists say.
        """
        if not getattr(self, 'music_enabled', False):
            return False
        if self.is_blocked(requester_node_id):
            return False
        admitted = requester_node_id in self.music_allowed_nodes or any(
            group in self.music_allowed_groups for group in self._get_groups_for_node(requester_node_id)
        )
        if not admitted:
            return False
        if step is not None and step not in self.music_steps:
            return False
        return all(name in self.music_adapters for name in adapters or ())

    def can_send_audio_to(self, peer_node_id: str) -> bool:
        """May this node hand its own audio to that peer to be transcribed?

        The opposite direction from `can_request_transcription`, and a separate
        list on purpose: a node that shares its Whisper with a friend has not
        thereby agreed that its own microphone may leave the machine.

        Empty lists mean never, and that is the whole safety of the automatic
        fallback built on this: a chain that defaulted to "any connected peer"
        would put a voice message on somebody else's disk on the strength of a
        failed model load. A peer named by hand — the `remote:node:alias`
        spelling — does not come through here at all, because choosing it is
        the consent.
        """
        if peer_node_id in self.transcription_send_to_nodes:
            return True

        for group in self._get_groups_for_node(peer_node_id):
            if group in self.transcription_send_to_groups:
                return True

        return False

    def get_available_models_for_peer(self, requester_node_id: str, all_models: List[str]) -> List[str]:
        """
        Returns the list of models that a peer is allowed to use.

        Args:
            requester_node_id: The node_id of the requesting peer
            all_models: List of all available models on this node

        Returns:
            List of model names the peer can use (empty if no access)
        """
        if not self.can_request_inference(requester_node_id):
            return []

        # If no specific models are restricted, return all available models
        if not self.compute_allowed_models:
            return all_models

        # Return intersection of allowed models and available models
        return [m for m in all_models if m in self.compute_allowed_models]

    def filter_device_context_for_peer(self, device_context: Dict, peer_id: str) -> Dict:
        """
        Filters device context based on firewall rules for a specific peer.
        Returns a new dict with only allowed fields.

        Args:
            device_context: The full device context dict to filter
            peer_id: The node_id of the requesting peer

        Returns:
            Filtered device context dict with only allowed fields
        """
        def filter_nested_dict(data: Dict, path_prefix: str) -> Dict:
            """Recursively filter nested dict based on firewall rules."""
            if not isinstance(data, dict):
                return data

            filtered = {}
            for key, value in data.items():
                current_path = f"{path_prefix}.{key}" if path_prefix else key
                resource_path = f"device_context.json:{current_path}"

                # Check for specific rule first (node > group)
                specific_rule = None
                if peer_id.startswith('dpc-node-'):
                    specific_rule = self._get_rule_for_resource('nodes', peer_id, resource_path)
                    if not specific_rule:
                        groups = self._get_groups_for_node(peer_id)
                        group_rules = [
                            self._get_rule_for_resource('groups', gn, resource_path)
                            for gn in groups
                        ]
                        group_rules = [r.lower() for r in group_rules if r]
                        if 'deny' in group_rules:
                            specific_rule = 'deny'
                        elif 'allow' in group_rules:
                            specific_rule = 'allow'

                # If there's a specific rule, use it - don't fall back to wildcard
                if specific_rule:
                    if specific_rule.lower() == 'allow':
                        if isinstance(value, dict):
                            # Allow access - but still recursively filter in case there are deny rules below
                            filtered[key] = filter_nested_dict(value, current_path)
                            # If nothing was allowed in the subtree, use the whole value
                            if not filtered[key] and value:
                                filtered[key] = deepcopy(value)
                        else:
                            # Leaf node - allow access
                            filtered[key] = deepcopy(value)
                    # else: specific deny - don't include this key
                else:
                    # No specific rule - check for wildcard access
                    wildcard_path = f"device_context.json:{current_path}.*"
                    if self.can_access(peer_id, wildcard_path):
                        # Allow access to all sub-fields
                        filtered[key] = deepcopy(value)
                    elif isinstance(value, dict):
                        # No direct access, but might have access to nested fields
                        nested_filtered = filter_nested_dict(value, current_path)
                        if nested_filtered:  # Only include if not empty
                            filtered[key] = nested_filtered

            return filtered

        # Filter top-level sections (hardware, software, metadata)
        filtered_context = {}
        for section_name, section_data in device_context.items():
            # Skip non-dict values at top level
            if not isinstance(section_data, dict):
                # Check if this top-level field is allowed
                resource_path = f"device_context.json:{section_name}"
                if self.can_access(peer_id, resource_path):
                    filtered_context[section_name] = deepcopy(section_data)
                continue

            resource_path = f"device_context.json:{section_name}"

            # Check for specific rule first (node > group)
            specific_rule = None
            if peer_id.startswith('dpc-node-'):
                specific_rule = self._get_rule_for_resource('nodes', peer_id, resource_path)
                if not specific_rule:
                    groups = self._get_groups_for_node(peer_id)
                    group_rules = [
                        self._get_rule_for_resource('groups', gn, resource_path)
                        for gn in groups
                    ]
                    group_rules = [r.lower() for r in group_rules if r]
                    if 'deny' in group_rules:
                        specific_rule = 'deny'
                    elif 'allow' in group_rules:
                        specific_rule = 'allow'

            # If there's a specific rule, use it - don't fall back to wildcard
            if specific_rule:
                if specific_rule.lower() == 'allow':
                    # Specific allow for entire section - but still recurse to check for deny rules within
                    filtered_section = filter_nested_dict(section_data, section_name)
                    if filtered_section:
                        filtered_context[section_name] = filtered_section
                    elif section_data:
                        # If recursion filtered everything out but section has data, respect that
                        pass
                # else: specific deny - don't include this section
            else:
                # No specific rule - check for wildcard access to section
                wildcard_path = f"device_context.json:{section_name}.*"
                if self.can_access(peer_id, wildcard_path):
                    # Wildcard allows - but still recurse to check for specific deny rules within
                    filtered_section = filter_nested_dict(section_data, section_name)
                    if filtered_section:
                        filtered_context[section_name] = filtered_section
                else:
                    # Recursively filter section contents
                    filtered_section = filter_nested_dict(section_data, section_name)
                    if filtered_section:  # Only include if not empty
                        filtered_context[section_name] = filtered_section

        return filtered_context

    @staticmethod
    def validate_config(config_dict: Dict[str, Any]) -> Tuple[bool, List[str]]:
        """
        Validate firewall configuration without applying it.

        Args:
            config_dict: The JSON configuration dict to validate

        Returns:
            Tuple of (is_valid, list of error messages)
        """
        errors = []

        try:
            # Validate top-level structure
            valid_top_level_keys = ['hub', 'blocked_nodes', 'knowledge_extraction', 'node_groups', 'file_groups', 'compute', 'transcription', 'music', 'nodes', 'groups', 'ai_scopes', 'device_sharing', 'file_transfer', 'image_transfer', 'notifications', 'dpc_agent', 'agent_profiles', '_comment']

            for key in config_dict.keys():
                if key not in valid_top_level_keys:
                    errors.append(f"Unknown top-level key: '{key}'")

            # Validate hub section
            if 'hub' in config_dict:
                if not isinstance(config_dict['hub'], dict):
                    errors.append("'hub' section must be a dictionary")
                else:
                    for resource_path, action in config_dict['hub'].items():
                        if resource_path.startswith('_'):
                            continue  # Skip comments
                        if action not in ['allow', 'deny']:
                            errors.append(f"Invalid action in hub: '{resource_path} = {action}' (should be 'allow' or 'deny')")

            # Validate blocked_nodes: a list of whole node ids, nothing else
            if 'blocked_nodes' in config_dict:
                blocked = config_dict['blocked_nodes']
                if not isinstance(blocked, list):
                    errors.append("'blocked_nodes' must be a list of node IDs")
                else:
                    for node_id in blocked:
                        if not isinstance(node_id, str) or not NODE_ID_RE.fullmatch(node_id):
                            errors.append(
                                f"Invalid node ID in blocked_nodes: {node_id!r} "
                                f"(should be 'dpc-node-' followed by 32 lowercase hex characters)"
                            )

            # Validate knowledge_extraction: the remembered Extract Knowledge targets
            if KNOWLEDGE_EXTRACTION_KEY in config_dict:
                section = config_dict[KNOWLEDGE_EXTRACTION_KEY]
                if not isinstance(section, dict):
                    errors.append(f"'{KNOWLEDGE_EXTRACTION_KEY}' section must be a dictionary")
                else:
                    for key in section:
                        if key != SEND_WITHOUT_ASKING_KEY and not str(key).startswith('_'):
                            errors.append(f"Unknown key in {KNOWLEDGE_EXTRACTION_KEY}: '{key}'")
                    entries = section.get(SEND_WITHOUT_ASKING_KEY, [])
                    label = f"{KNOWLEDGE_EXTRACTION_KEY}.{SEND_WITHOUT_ASKING_KEY}"
                    if not isinstance(entries, list):
                        errors.append(f"'{label}' must be a list of target entries")
                    else:
                        for index, entry in enumerate(entries):
                            where = f"{label}[{index}]"
                            if not isinstance(entry, dict):
                                errors.append(f"'{where}' must be an object")
                                continue
                            for key, value in entry.items():
                                if key not in KNOWLEDGE_EXTRACTION_ENTRY_FIELDS:
                                    errors.append(f"Unknown field in {where}: '{key}'")
                                elif value is not None and not isinstance(value, str):
                                    errors.append(f"'{where}.{key}' must be a string or null, not {value!r}")
                            # An entry that names neither a model nor a peer would match a target that has neither.
                            if not any(isinstance(entry.get(k), str) and entry[k]
                                       for k in ('provider_alias', 'compute_host')):
                                errors.append(f"'{where}' must name a provider_alias or a compute_host")
                            host = entry.get('compute_host')
                            if isinstance(host, str) and host and not NODE_ID_RE.fullmatch(host):
                                errors.append(f"Invalid node ID in {where}.compute_host: {host!r}")

            # Validate node_groups section
            if 'node_groups' in config_dict:
                if not isinstance(config_dict['node_groups'], dict):
                    errors.append("'node_groups' section must be a dictionary")
                else:
                    for group_name, node_list in config_dict['node_groups'].items():
                        if group_name.startswith('_'):
                            continue  # Skip comments
                        if not isinstance(node_list, list):
                            errors.append(f"Node group '{group_name}' must be a list of node IDs")
                        else:
                            for node_id in node_list:
                                if not node_id.startswith('dpc-node-'):
                                    errors.append(f"Invalid node ID in group '{group_name}': '{node_id}' (should start with 'dpc-node-')")

            # Validate file_groups section
            if 'file_groups' in config_dict:
                if not isinstance(config_dict['file_groups'], dict):
                    errors.append("'file_groups' section must be a dictionary")
                else:
                    for group_name, file_list in config_dict['file_groups'].items():
                        if group_name.startswith('_'):
                            continue  # Skip comments
                        if not isinstance(file_list, list):
                            errors.append(f"File group '{group_name}' must be a list of file patterns")

            # Validate compute section
            if 'compute' in config_dict:
                compute = config_dict['compute']
                if not isinstance(compute, dict):
                    errors.append("'compute' section must be a dictionary")
                else:
                    if 'enabled' in compute and not isinstance(compute['enabled'], bool):
                        errors.append("'compute.enabled' must be a boolean (true or false)")

                    if 'allow_nodes' in compute and not isinstance(compute['allow_nodes'], list):
                        errors.append("'compute.allow_nodes' must be a list")

                    if 'allow_groups' in compute and not isinstance(compute['allow_groups'], list):
                        errors.append("'compute.allow_groups' must be a list")

                    if 'allowed_models' in compute and not isinstance(compute['allowed_models'], list):
                        errors.append("'compute.allowed_models' must be a list")

                    if 'serving_alias' in compute and compute['serving_alias'] is not None \
                            and not isinstance(compute['serving_alias'], str):
                        errors.append("'compute.serving_alias' must be a provider alias (a string) or null")

                    errors.extend(ContextFirewall._compute_list_errors(compute))

            # Validate transcription section
            if 'transcription' in config_dict:
                transcription = config_dict['transcription']
                if not isinstance(transcription, dict):
                    errors.append("'transcription' section must be a dictionary")
                else:
                    if 'enabled' in transcription and not isinstance(transcription['enabled'], bool):
                        errors.append("'transcription.enabled' must be a boolean (true or false)")

                    if 'allow_nodes' in transcription and not isinstance(transcription['allow_nodes'], list):
                        errors.append("'transcription.allow_nodes' must be a list")

                    if 'allow_groups' in transcription and not isinstance(transcription['allow_groups'], list):
                        errors.append("'transcription.allow_groups' must be a list")

                    if 'allowed_models' in transcription and not isinstance(transcription['allowed_models'], list):
                        errors.append("'transcription.allowed_models' must be a list")

                    if 'send_to_nodes' in transcription and not isinstance(transcription['send_to_nodes'], list):
                        errors.append("'transcription.send_to_nodes' must be a list")

                    if 'send_to_groups' in transcription and not isinstance(transcription['send_to_groups'], list):
                        errors.append("'transcription.send_to_groups' must be a list")

            # Validate music section (ADR-054 D2)
            if 'music' in config_dict:
                music = config_dict['music']
                if not isinstance(music, dict):
                    errors.append("'music' section must be a dictionary")
                else:
                    if 'enabled' in music and not isinstance(music['enabled'], bool):
                        errors.append("'music.enabled' must be a boolean (true or false)")
                    for key in ('allow_nodes', 'allow_groups', 'steps', 'adapters'):
                        if key in music and not (isinstance(music[key], list)
                                                 and all(isinstance(v, str) for v in music[key])):
                            errors.append(f"'music.{key}' must be a list of strings")
                    wait = music.get('peer_wait_s')
                    if 'peer_wait_s' in music and (isinstance(wait, bool) or not isinstance(wait, int) or wait <= 0):
                        errors.append("'music.peer_wait_s' must be a whole number of seconds above 0")
                    steps = music.get('steps') if isinstance(music.get('steps'), list) else []
                    unknown = [s for s in steps if isinstance(s, str) and s not in MUSIC_STEPS]
                    if unknown:
                        errors.append(f"'music.steps' names unknown step(s) {', '.join(unknown)} "
                                      f"(known: {', '.join(MUSIC_STEPS)})")

            # Validate nodes section
            if 'nodes' in config_dict:
                if not isinstance(config_dict['nodes'], dict):
                    errors.append("'nodes' section must be a dictionary")
                else:
                    for node_id, rules in config_dict['nodes'].items():
                        if node_id.startswith('_'):
                            continue  # Skip comments
                        if not node_id.startswith('dpc-node-'):
                            errors.append(f"Invalid node ID: '{node_id}' (should start with 'dpc-node-')")
                        if not isinstance(rules, dict):
                            errors.append(f"Rules for node '{node_id}' must be a dictionary")
                        else:
                            for resource_path, action in rules.items():
                                if resource_path.startswith('_'):  # Skip nested comment fields
                                    continue
                                if action not in ['allow', 'deny']:
                                    errors.append(f"Invalid action for node '{node_id}': '{resource_path} = {action}' (should be 'allow' or 'deny')")
                                # A node's entry is the one way to narrow a node group for one
                                # node; a typo in it would narrow nothing (Zcode #120).
                                agent_entry = _agent_entry_error(resource_path)
                                if agent_entry:
                                    errors.append(f"Node '{node_id}': {agent_entry}")
                                elif (action == 'allow' and (
                                        str(resource_path).startswith(AGENT_LAYER_ENTRY + ":")
                                        or resource_path == SHAREABLE_SKILLS_ENTRY)):
                                    # A node's entry only narrows a node group (ADR-049
                                    # Decision 3); an allow there would read as a grant.
                                    errors.append(f"Node '{node_id}': '{resource_path}' can only be "
                                                  f"'deny' under a node; grant it in a node group")

            # Validate groups section
            if 'groups' in config_dict:
                if not isinstance(config_dict['groups'], dict):
                    errors.append("'groups' section must be a dictionary")
                else:
                    known_node_groups = {
                        name for name in (config_dict.get('node_groups') or {})
                        if isinstance(name, str) and not name.startswith('_')}
                    for group_name, rules in config_dict['groups'].items():
                        if group_name.startswith('_'):
                            continue  # Skip comments
                        # A typo here used to close everything without a word (ADR-049
                        # Decision 3): a node group's rules need the node group.
                        if group_name not in known_node_groups:
                            errors.append(f"Rules for group '{group_name}': no node group of that "
                                          f"name in 'node_groups'")
                        if not isinstance(rules, dict):
                            errors.append(f"Rules for group '{group_name}' must be a dictionary")
                        else:
                            for resource_path, action in rules.items():
                                if resource_path.startswith('_'):  # Skip nested comment fields
                                    continue
                                if action not in ['allow', 'deny']:
                                    errors.append(f"Invalid action for group '{group_name}': '{resource_path} = {action}' (should be 'allow' or 'deny')")
                                agent_entry = _agent_entry_error(resource_path)
                                if agent_entry:
                                    errors.append(f"Group '{group_name}': {agent_entry}")

            # Validate ai_scopes section
            if 'ai_scopes' in config_dict:
                if not isinstance(config_dict['ai_scopes'], dict):
                    errors.append("'ai_scopes' section must be a dictionary")
                else:
                    for scope_name, rules in config_dict['ai_scopes'].items():
                        if scope_name.startswith('_'):
                            continue  # Skip comments
                        if not isinstance(rules, dict):
                            errors.append(f"Rules for AI scope '{scope_name}' must be a dictionary")
                        else:
                            for resource_path, action in rules.items():
                                if resource_path.startswith('_'):  # Skip nested comment fields
                                    continue
                                if action not in ['allow', 'deny']:
                                    errors.append(f"Invalid action for AI scope '{scope_name}': '{resource_path} = {action}' (should be 'allow' or 'deny')")

            # Validate device_sharing section
            if 'device_sharing' in config_dict:
                if not isinstance(config_dict['device_sharing'], dict):
                    errors.append("'device_sharing' section must be a dictionary")
                else:
                    for sharing_scope, rules in config_dict['device_sharing'].items():
                        if sharing_scope.startswith('_'):
                            continue  # Skip comments
                        if not isinstance(rules, dict):
                            errors.append(f"Rules for device sharing scope '{sharing_scope}' must be a dictionary")
                        else:
                            for resource_path, action in rules.items():
                                if resource_path.startswith('_'):  # Skip nested comment fields
                                    continue
                                if action not in ['allow', 'deny']:
                                    errors.append(f"Invalid action for device sharing scope '{sharing_scope}': '{resource_path} = {action}' (should be 'allow' or 'deny')")

            # Validate file_transfer section
            if 'file_transfer' in config_dict:
                file_transfer = config_dict['file_transfer']
                if not isinstance(file_transfer, dict):
                    errors.append("'file_transfer' section must be a dictionary")
                else:
                    if 'allow_nodes' in file_transfer:
                        if not isinstance(file_transfer['allow_nodes'], list):
                            errors.append("'file_transfer.allow_nodes' must be a list")
                        else:
                            for node_id in file_transfer['allow_nodes']:
                                if not node_id.startswith('dpc-node-'):
                                    errors.append(f"Invalid node ID in file_transfer.allow_nodes: '{node_id}' (should start with 'dpc-node-')")

                    if 'allow_groups' in file_transfer:
                        if not isinstance(file_transfer['allow_groups'], list):
                            errors.append("'file_transfer.allow_groups' must be a list")

                    if 'max_size_mb' in file_transfer:
                        if not isinstance(file_transfer['max_size_mb'], (int, float)):
                            errors.append("'file_transfer.max_size_mb' must be a number")
                        elif file_transfer['max_size_mb'] <= 0:
                            errors.append("'file_transfer.max_size_mb' must be greater than 0")

                    if 'allowed_mime_types' in file_transfer:
                        if not isinstance(file_transfer['allowed_mime_types'], list):
                            errors.append("'file_transfer.allowed_mime_types' must be a list")

                    if FILE_TRANSFER_PROVED_CONNECTION_KEY in file_transfer:
                        label = f"file_transfer.{FILE_TRANSFER_PROVED_CONNECTION_KEY}"
                        entry = file_transfer[FILE_TRANSFER_PROVED_CONNECTION_KEY]
                        if not isinstance(entry, dict):
                            errors.append(f"'{label}' must be a dictionary")
                        else:
                            allow = entry.get('file_transfer.allow')
                            if allow is not None and allow not in FILE_TRANSFER_PROVED_CONNECTION_ALLOW_VALUES:
                                errors.append(f"'{label}.file_transfer.allow' must be 'allow', 'ask' or 'deny', not {allow!r}")
                            size = entry.get('file_transfer.max_size_mb')
                            # None (the editor's empty field) and 0 both mean no limit, as for a node entry
                            if size is not None and (isinstance(size, bool) or not isinstance(size, (int, float)) or size < 0):
                                errors.append(f"'{label}.file_transfer.max_size_mb' must be a number, 0 or more")
                            mimes = entry.get('file_transfer.allowed_mime_types')
                            if mimes is not None and (not isinstance(mimes, list) or not all(isinstance(m, str) for m in mimes)):
                                errors.append(f"'{label}.file_transfer.allowed_mime_types' must be a list of strings")

            # Validate notifications section
            if 'notifications' in config_dict:
                notifications = config_dict['notifications']
                if not isinstance(notifications, dict):
                    errors.append("'notifications' section must be a dictionary")
                else:
                    if 'enabled' in notifications and not isinstance(notifications['enabled'], bool):
                        errors.append("'notifications.enabled' must be a boolean (true or false)")

                    if 'events' in notifications:
                        if not isinstance(notifications['events'], dict):
                            errors.append("'notifications.events' must be a dictionary")
                        else:
                            for event_name, enabled in notifications['events'].items():
                                if not isinstance(enabled, bool):
                                    errors.append(f"'notifications.events.{event_name}' must be a boolean (true or false)")

            # Validate dpc_agent section
            if 'dpc_agent' in config_dict:
                dpc_agent = config_dict['dpc_agent']
                if not isinstance(dpc_agent, dict):
                    errors.append("'dpc_agent' section must be a dictionary")
                else:
                    if 'enabled' in dpc_agent and not isinstance(dpc_agent['enabled'], bool):
                        errors.append("'dpc_agent.enabled' must be a boolean (true or false)")

                    if 'personal_context_access' in dpc_agent and not isinstance(dpc_agent['personal_context_access'], bool):
                        errors.append("'dpc_agent.personal_context_access' must be a boolean")

                    if 'device_context_access' in dpc_agent and not isinstance(dpc_agent['device_context_access'], bool):
                        errors.append("'dpc_agent.device_context_access' must be a boolean")

                    if 'human_knowledge_access' in dpc_agent and not isinstance(dpc_agent['human_knowledge_access'], bool):
                        errors.append("'dpc_agent.human_knowledge_access' must be a boolean")

                    history = dpc_agent.get('history')
                    if (isinstance(history, dict) and 'archive_include_groups' in history
                            and not isinstance(history['archive_include_groups'], bool)):
                        errors.append("'dpc_agent.history.archive_include_groups' must be a boolean (true or false)")
                    glob_mem = dpc_agent.get('memory')
                    if glob_mem is not None and not isinstance(glob_mem, dict):
                        errors.append("'dpc_agent.memory' must be a dictionary")
                    elif isinstance(glob_mem, dict):
                        if ('include_group_knowledge' in glob_mem
                                and not isinstance(glob_mem['include_group_knowledge'], bool)):
                            errors.append("'dpc_agent.memory.include_group_knowledge' must be a boolean (true or false)")
                        # The node's own node group (ADR-048 Amendment 2): checked as a profile's.
                        error = _own_node_group_error(glob_mem, 'dpc_agent.memory', config_dict)
                        if error:
                            errors.append(error)

                    if 'tools' in dpc_agent:
                        tools = dpc_agent['tools']
                        if not isinstance(tools, dict):
                            errors.append("'dpc_agent.tools' must be a dictionary")
                        else:
                            # Which names exist is the registry's business, not a
                            # list maintained here (see _known_tool_names).
                            valid_tools = _known_tool_names()
                            for tool_name, tool_enabled in tools.items():
                                if not _is_tool_key(tool_name):
                                    continue  # Comments and run_shell metadata
                                if valid_tools is not None and tool_name not in valid_tools:
                                    logger.warning("No registered tool named '%s' — key in dpc_agent.tools is ignored", tool_name)
                                if not isinstance(tool_enabled, bool):
                                    errors.append(f"'dpc_agent.tools.{tool_name}' must be a boolean")

                    # Validate skills settings (v0.20.0+)
                    if 'skills' in dpc_agent:
                        skills = dpc_agent['skills']
                        if not isinstance(skills, dict):
                            errors.append("'dpc_agent.skills' must be a dictionary")
                        else:
                            bool_fields = ('self_modify', 'create_new', 'rewrite_existing',
                                           'accept_peer_skills', 'auto_announce_to_dht')
                            for field in bool_fields:
                                if field in skills and not isinstance(skills[field], bool):
                                    errors.append(f"'dpc_agent.skills.{field}' must be a boolean")

            # Validate agent_profiles section (v0.19.0+)
            if 'agent_profiles' in config_dict:
                agent_profiles = config_dict['agent_profiles']
                if not isinstance(agent_profiles, dict):
                    errors.append("'agent_profiles' section must be a dictionary")
                else:
                    for profile_name, profile_config in agent_profiles.items():
                        if profile_name.startswith('_'):
                            continue  # Skip comments
                        if not isinstance(profile_config, dict):
                            errors.append(f"Agent profile '{profile_name}' must be a dictionary")
                        else:
                            # Validate profile fields (inherit from dpc_agent structure)
                            if 'enabled' in profile_config and not isinstance(profile_config['enabled'], bool):
                                errors.append(f"'agent_profiles.{profile_name}.enabled' must be a boolean")
                            if 'personal_context_access' in profile_config and not isinstance(profile_config['personal_context_access'], bool):
                                errors.append(f"'agent_profiles.{profile_name}.personal_context_access' must be a boolean")
                            if 'device_context_access' in profile_config and not isinstance(profile_config['device_context_access'], bool):
                                errors.append(f"'agent_profiles.{profile_name}.device_context_access' must be a boolean")
                            if 'human_knowledge_access' in profile_config and not isinstance(profile_config['human_knowledge_access'], bool):
                                errors.append(f"'agent_profiles.{profile_name}.human_knowledge_access' must be a boolean")
                            # Opens other conversations' archives (ARCHIVE-GROUP-ACCESS): a bool only.
                            history = profile_config.get('history')
                            if (isinstance(history, dict) and 'archive_include_groups' in history
                                    and not isinstance(history['archive_include_groups'], bool)):
                                errors.append(f"'agent_profiles.{profile_name}.history.archive_include_groups' "
                                              "must be a boolean (true or false)")
                            # Validate tools
                            if 'tools' in profile_config:
                                tools = profile_config['tools']
                                if not isinstance(tools, dict):
                                    errors.append(f"'agent_profiles.{profile_name}.tools' must be a dictionary")
                                else:
                                    # Same source as dpc_agent above: the registry.
                                    valid_tools = _known_tool_names()
                                    for tool_name, tool_enabled in tools.items():
                                        if not _is_tool_key(tool_name):
                                            continue  # Comments and run_shell metadata
                                        if valid_tools is not None and tool_name not in valid_tools:
                                            logger.warning("No registered tool named '%s' — key in agent_profiles.%s.tools is ignored", tool_name, profile_name)
                                        if not isinstance(tool_enabled, bool):
                                            errors.append(f"'agent_profiles.{profile_name}.tools.{tool_name}' must be a boolean")
                            # Memory switches, read live on every turn (agent.py): a bad
                            # value is refused here rather than met mid-turn.
                            if 'memory' in profile_config:
                                mem = profile_config['memory']
                                where = f"agent_profiles.{profile_name}.memory"
                                if not isinstance(mem, dict):
                                    errors.append(f"'{where}' must be a dictionary")
                                else:
                                    # include_group_knowledge: ADR-056 Decision 5, bool only.
                                    for field in ('enabled', 'active_recall', 'include_group_knowledge'):
                                        if field in mem and not isinstance(mem[field], bool):
                                            errors.append(f"'{where}.{field}' must be a boolean (true or false)")
                                    if 'max_recall_results' in mem:
                                        n = mem['max_recall_results']
                                        if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= 10:
                                            errors.append(
                                                f"'{where}.max_recall_results' must be a whole number from 1 to 10 "
                                                "(to turn the hints off, clear Active Recall)")
                                    # Who sees each memory layer (ADR-048). A wrong mark
                                    # would silently open or close a layer, so refuse it.
                                    if 'layer_audience' in mem:
                                        marks = mem['layer_audience']
                                        if not isinstance(marks, dict):
                                            errors.append(f"'{where}.layer_audience' must be a dictionary")
                                        else:
                                            for layer, value in marks.items():
                                                if layer not in ('L5', 'L6', 'EXT'):
                                                    errors.append(
                                                        f"'{where}.layer_audience' has key '{layer}'; "
                                                        "the keys are L5, L6 and EXT")
                                                elif value not in ('private', 'shared'):
                                                    errors.append(
                                                        f"'{where}.layer_audience.{layer}' must be "
                                                        "'private' or 'shared'")
                                    # A typo here would mean "no own nodes" with nobody told.
                                    error = _own_node_group_error(mem, where, config_dict)
                                    if error:
                                        errors.append(error)

            # Validate image_transfer section
            if 'image_transfer' in config_dict:
                img_transfer = config_dict['image_transfer']
                if not isinstance(img_transfer, dict):
                    errors.append("'image_transfer' section must be a dictionary")
                else:
                    # Validate auto_accept_threshold_mb
                    if 'auto_accept_threshold_mb' in img_transfer:
                        threshold = img_transfer['auto_accept_threshold_mb']
                        if not isinstance(threshold, (int, float)):
                            errors.append("'image_transfer.auto_accept_threshold_mb' must be a number")
                        elif threshold < 0:
                            errors.append("'image_transfer.auto_accept_threshold_mb' must be non-negative (0 or greater)")

                    # Validate allowed_sources
                    if 'allowed_sources' in img_transfer:
                        sources = img_transfer['allowed_sources']
                        if not isinstance(sources, list):
                            errors.append("'image_transfer.allowed_sources' must be a list")
                        else:
                            valid_sources = {"clipboard", "file", "camera"}
                            for source in sources:
                                if source not in valid_sources:
                                    errors.append(f"Invalid source '{source}' in image_transfer.allowed_sources (valid options: {valid_sources})")

                    # Validate max_size_mb
                    if 'max_size_mb' in img_transfer:
                        max_size = img_transfer['max_size_mb']
                        if not isinstance(max_size, (int, float)):
                            errors.append("'image_transfer.max_size_mb' must be a number")
                        elif max_size <= 0:
                            errors.append("'image_transfer.max_size_mb' must be positive (greater than 0)")

                    # Validate save_screenshots_to_disk
                    if 'save_screenshots_to_disk' in img_transfer:
                        save_to_disk = img_transfer['save_screenshots_to_disk']
                        if not isinstance(save_to_disk, bool):
                            errors.append("'image_transfer.save_screenshots_to_disk' must be a boolean (true or false)")

        except Exception as e:
            errors.append(f"Validation error: {str(e)}")

        return (len(errors) == 0, errors)

    def reload(self) -> Tuple[bool, str]:
        """
        Reload firewall rules from disk.

        Returns:
            Tuple of (success, message)
        """
        try:
            # Validate the file first
            config_text = self.access_file_path.read_text()
            try:
                config_dict = json.loads(config_text)
            except json.JSONDecodeError as e:
                return (False, f"Firewall reload failed - invalid JSON: {str(e)}")

            is_valid, errors = self.validate_config(config_dict)

            if not is_valid:
                error_msg = "Firewall reload failed - validation errors:\n" + "\n".join(errors)
                return (False, error_msg)

            # Re-load the rules
            logger.info("Reloading firewall rules from disk")
            self._load_rules()
            logger.info("Firewall rules reloaded successfully")

            return (True, "Firewall rules reloaded successfully")

        except Exception as e:
            return (False, f"Firewall reload failed: {str(e)}")

    def remembered_extraction_targets(self) -> List[Dict[str, Any]]:
        """The Extract Knowledge targets the owner chose "don't ask again" for.

        Read from the loaded rules; a malformed section yields nothing, which
        means every target asks.
        """
        section = self.rules.get(KNOWLEDGE_EXTRACTION_KEY)
        entries = section.get(SEND_WITHOUT_ASKING_KEY) if isinstance(section, dict) else None
        if not isinstance(entries, list):
            return []
        return [dict(e) for e in entries if isinstance(e, dict)]

    def get_rules_as_dict(self) -> Dict[str, Any]:
        """Read raw rules from disk as a JSON dict."""
        config_text = self.access_file_path.read_text()
        return json.loads(config_text)

    @staticmethod
    def find_missing_sandbox_paths(config_dict: Dict[str, Any]) -> List[str]:
        """Report extended sandbox paths that do not exist on disk.

        Non-existent paths are legal (a path may be created later), so this
        never blocks a save — but a typo silently produces a dead rule that
        only surfaces when an agent is denied. Surfacing it at save time is
        what makes the difference.

        Path handling matches _normalize_path: pathlib expanduser, no manual
        separator logic, so it behaves the same on Windows and POSIX.
        """
        warnings: List[str] = []

        def scan(section: Dict[str, Any], label: str) -> None:
            sandbox = section.get('sandbox_extensions')
            if not isinstance(sandbox, dict):
                return
            for kind in ('read_only', 'read_write'):
                for raw in sandbox.get(kind, []) or []:
                    if not raw:
                        continue
                    try:
                        if not Path(raw).expanduser().exists():
                            warnings.append(f"{label}.{kind}: path does not exist — {raw}")
                    except (OSError, ValueError):
                        warnings.append(f"{label}.{kind}: invalid path — {raw}")

        dpc_agent = config_dict.get('dpc_agent')
        if isinstance(dpc_agent, dict):
            scan(dpc_agent, 'dpc_agent.sandbox_extensions')

        for profile_name, profile in (config_dict.get('agent_profiles') or {}).items():
            if isinstance(profile, dict):
                scan(profile, f"agent_profiles.{profile_name}.sandbox_extensions")

        return warnings

    def _repair_indexed_paths(self, rules_dict: Dict[str, Any],
                              guess_renames: bool = False) -> List[Tuple[str, str]]:
        """Re-attach index flags to the access paths they belong to, in place.

        The UI writes an index flag as a copy of the access-path string, so editing a
        path strands the old spelling in `indexed_paths` where it matches nothing and
        the root stops being indexed without a word. Repairing on save keeps the file
        honest; `collect_extended_files` repairs the same way at read time, so an
        unsaved config still indexes correctly.
        """
        from dpc_client_core.dpc_agent.extended_paths_index import reconcile_indexed_paths

        scopes: List[Tuple[str, Dict[str, Any]]] = []
        global_sandbox = (rules_dict.get('dpc_agent') or {}).get('sandbox_extensions')
        if isinstance(global_sandbox, dict):
            scopes.append(("dpc_agent", global_sandbox))
        for name, profile in (rules_dict.get('agent_profiles') or {}).items():
            sandbox = (profile or {}).get('sandbox_extensions')
            if isinstance(sandbox, dict):
                scopes.append((name, sandbox))

        report: List[Tuple[str, str]] = []
        for scope, sandbox in scopes:
            indexed = sandbox.get('indexed_paths')
            if not isinstance(indexed, list) or not indexed:
                continue
            repaired, changes = reconcile_indexed_paths(sandbox, indexed, guess_renames)
            if changes:
                sandbox['indexed_paths'] = repaired
                report.extend((scope, line) for line in changes)
        return report

    def save_rules_from_dict(self, rules_dict: Dict[str, Any]) -> Tuple[bool, str, List[str]]:
        """Validate, write, and reload rules from a dict.

        Rolls back file on failed reload so disk and runtime stay consistent.

        Returns:
            (success, message, errors)
        """
        is_valid, errors = self.validate_config(rules_dict)
        if not is_valid:
            return (False, "Validation failed", errors)

        path_warnings = self.find_missing_sandbox_paths(rules_dict)
        for warning in path_warnings:
            logger.warning("Firewall save: %s", warning)

        for scope, line in self._repair_indexed_paths(rules_dict):
            logger.warning("Firewall save: %s: %s", scope, line)

        backup = self.access_file_path.read_text() if self.access_file_path.exists() else None

        rules_text = json.dumps(rules_dict, indent=2)
        self._replace_rules_file(rules_text)

        success, message = self.reload()
        if not success and backup is not None:
            self._replace_rules_file(backup)
            logger.warning("Rolled back firewall rules after failed reload")

        if success and path_warnings:
            message = f"{message} — {len(path_warnings)} path(s) do not exist:\n" + "\n".join(path_warnings)

        return (success, message, [])

    def _replace_rules_file(self, text: str) -> None:
        """Write the rules file whole or not at all: a temp file beside it, then
        os.replace. write_text truncated first, so a crash mid-write left an
        empty or half file — and with it, every block and every deny gone."""
        tmp = self.access_file_path.with_name(self.access_file_path.name + ".tmp")
        tmp.write_text(text)
        os.replace(tmp, self.access_file_path)

    # --- Block / Unblock (blocked_nodes) ---

    def names_node(self, node_id: Any) -> bool:
        """Whether the owner put `node_id` into these rules: a member of a node group, in
        an allow list (`NODE_ALLOW_LISTS`), or with an `allow` of its own. A blocked node
        is not named, whatever else names it, and neither is one that is only denied."""
        if not isinstance(node_id, str) or not NODE_ID_RE.fullmatch(node_id) or self.is_blocked(node_id):
            return False

        def section(rules: Any, key: str) -> Dict[str, Any]:
            value = rules.get(key) if isinstance(rules, dict) else None
            return value if isinstance(value, dict) else {}

        lists = [members for group, members in section(self.rules, 'node_groups').items()
                 if not group.startswith('_')]
        for name in self.rules:
            lists.extend(section(self.rules, name).get(key) for key in NODE_ALLOW_LISTS)
        if any(isinstance(members, list) and node_id in members for members in lists):
            return True
        return any(
            isinstance(value, str) and value.lower() == 'allow'
            for entries in (section(self.rules, 'nodes'), section(section(self.rules, 'file_transfer'), 'nodes'))
            for key, value in section(entries, node_id).items() if not key.startswith('_')
        )

    def is_blocked(self, node_id: Any) -> bool:
        """`node_id` is in `blocked_nodes`: no session, no dial, no relay, no gossip,
        no file, no wake, and no reply from the DHT.

        In the DHT a node names itself and nothing proves it (RPCs are unsigned),
        so a block by id there stops a client that keeps its id, not one that
        lies about it. Signing the RPCs is a separate card.
        """
        return isinstance(node_id, str) and node_id in getattr(self, 'blocked_nodes', ())

    @staticmethod
    def _remove_node_mentions(rules: Any, node_id: str, path: str = "") -> List[str]:
        """Remove, in place, every mention of `node_id` anywhere in `rules`.

        A mention is a dict key, a dict value or a list entry that IS the id. A
        string that only contains it is not a rule about the node and stays:
        an agent's sandbox path to `conversations/<node id>/files` would lose
        its middle and point at nothing. Walked over the whole structure rather
        than a list of sections, so a section added later is covered too.
        `blocked_nodes` at the top is left alone. Returns the dotted path of
        each removed dict entry, and of the list each removed list entry stood in.
        """
        removed: List[str] = []
        if isinstance(rules, dict):
            for key in list(rules.keys()):
                if not path and key == 'blocked_nodes':
                    continue
                here = f"{path}.{key}" if path else str(key)
                value = rules[key]
                if key == node_id or value == node_id:
                    del rules[key]
                    removed.append(here)
                else:
                    removed.extend(ContextFirewall._remove_node_mentions(value, node_id, here))
        elif isinstance(rules, list):
            kept = []
            for index, value in enumerate(rules):
                if value == node_id:
                    removed.append(path)
                    continue
                # A remembered Extract Knowledge target on this peer goes whole:
                # without its compute_host it would be a different target's yes.
                if (path == f"{KNOWLEDGE_EXTRACTION_KEY}.{SEND_WITHOUT_ASKING_KEY}"
                        and isinstance(value, dict) and value.get('compute_host') == node_id):
                    removed.append(f"{path}[{index}]")
                    continue
                removed.extend(ContextFirewall._remove_node_mentions(value, node_id, f"{path}[{index}]"))
                kept.append(value)
            rules[:] = kept
        return removed

    def block_node(self, node_id: str) -> Tuple[bool, str, List[str]]:
        """Add `node_id` to `blocked_nodes` and remove every other mention of it.

        Irreversible for the removed rules: `unblock_node` restores none of
        them. One save, through the same validation as the editor's.
        Returns (success, message, removed_paths).
        """
        rules = self.get_rules_as_dict()
        removed = self._remove_node_mentions(rules, node_id)
        blocked = rules.get('blocked_nodes')
        if not isinstance(blocked, list):
            blocked = []
        if node_id not in blocked:
            blocked.append(node_id)
        rules['blocked_nodes'] = blocked
        success, message, errors = self.save_rules_from_dict(rules)
        if not success:
            return (False, "; ".join([message, *errors]), [])
        logger.info("Blocked %s; removed %d rule(s) naming it", node_id, len(removed))
        return (True, message, removed)

    def unblock_node(self, node_id: str) -> Tuple[bool, str]:
        """Remove `node_id` from `blocked_nodes` and nothing else."""
        rules = self.get_rules_as_dict()
        blocked = rules.get('blocked_nodes')
        if not isinstance(blocked, list) or node_id not in blocked:
            return (False, f"{node_id} is not blocked")
        rules['blocked_nodes'] = [n for n in blocked if n != node_id]
        success, message, errors = self.save_rules_from_dict(rules)
        if not success:
            return (False, "; ".join([message, *errors]))
        logger.info("Unblocked %s", node_id)
        return (True, message)


# --- Self-testing block ---
if __name__ == '__main__':
    dummy_rules = {
        "file_groups": {
            "work": ["work_*.json"],
            "personal": ["personal.json"]
        },
        "node_groups": {
            "colleagues": ["dpc-node-alice-123", "dpc-node-bob-456"],
            "friends": ["dpc-node-boris-xyz"]
        },
        "hub": {
            "personal.json:profile.name": "allow",
            "work_main.json:skills.python": "allow"
        },
        "ai_scopes": {
            "work": {
                "@work:*": "allow",
                "@personal:profile.*": "deny"
            }
        },
        "groups": {
            "colleagues": {
                "work_main.json:availability": "allow",
                "work_main.json:skills.*": "allow"
            }
        },
        "nodes": {
            "dpc-node-boris-xyz": {
                "personal.json:*": "allow",
                "work_main.json:public_summary": "allow",
                "work_main.json:internal_notes": "deny"
            }
        }
    }

    test_file = Path("test_access.json")
    test_file.write_text(json.dumps(dummy_rules, indent=2))

    firewall = ContextFirewall(test_file)

    print("--- Testing Firewall Logic (JSON version) ---")

    # Test Hub access
    assert firewall.can_access("hub", "personal.json:profile.name") == True
    assert firewall.can_access("hub", "personal.json:profile.age") == False
    print("[PASS] Hub tests passed.")

    # Test AI Scope access
    assert firewall.can_access("ai_scope:work", "work_main.json:availability") == True
    assert firewall.can_access("ai_scope:work", "work_project_alpha.json:details") == True
    assert firewall.can_access("ai_scope:work", "personal.json:profile.name") == False  # Denied by specific rule
    print("[PASS] AI Scope tests passed.")

    # Test Node access (specificity)
    assert firewall.can_access("dpc-node-boris-xyz", "personal.json:profile.name") == True
    assert firewall.can_access("dpc-node-boris-xyz", "work_main.json:public_summary") == True
    assert firewall.can_access("dpc-node-boris-xyz", "work_main.json:internal_notes") == False  # Denied by specific rule
    print("[PASS] Node tests passed.")

    # Test Group access
    assert firewall.can_access("dpc-node-alice-123", "work_main.json:availability") == True
    assert firewall.can_access("dpc-node-alice-123", "work_main.json:skills.python") == True
    assert firewall.can_access("dpc-node-bob-456", "work_main.json:skills.javascript") == True
    assert firewall.can_access("dpc-node-alice-123", "personal.json:profile.name") == False  # No access to personal
    print("[PASS] Group tests passed.")

    # Test default deny
    assert firewall.can_access("dpc-node-carol-abc", "personal.json:profile.name") == False
    print("[PASS] Default deny test passed.")

    test_file.unlink()
    print("\nAll tests passed!")
