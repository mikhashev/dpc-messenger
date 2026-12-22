"""
P2P Coordinator - Coordinates P2P connection lifecycle and request handling.

Extracted from service.py as part of Pre-Phase 2 refactoring (Priority 2).
This coordinator provides a clean API layer between CoreService and P2PManager.
Expanded in Phase C Step 5 with incoming P2P request handlers.
"""

import asyncio
import contextlib
import logging
import time
from copy import deepcopy
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
import websockets
from dpc_protocol.protocol import (
    REFUSAL_IDENTITY_UNPROVED,
    REFUSAL_INSUFFICIENT_HOST_RESOURCES,
    REFUSAL_PROVIDER_LOADING,
    REFUSAL_PROVIDER_UNAVAILABLE,
    PeerRefused,
)

from .managers.file_transfer_manager import USER_REJECTED_REASON
from .managers.offer_answers import ACCEPTED, REJECTED
from .firewall import (
    FILE_TRANSFER_PROVED_CONNECTION_DEFAULT,
    FILE_TRANSFER_PROVED_CONNECTION_KEY,
    SERVING_LOCAL_KEY,
    SERVING_VENDOR_KEY,
    AppliedTariff,
    ServingLists,
    onward_sharing_refusal,
)
from .node_ledger import ENGINE_FIELDS, NodeLedger, default_ledger, response_counts, tariff_amount_for, usage_row
from .action_ledger import RepeatCollapser, record_and_log
from .guest_vendor_quota import guest_vendor_quota_refusal

logger = logging.getLogger(__name__)

# How deep each effort word thinks, shallow to deep. Chat templates list their
# words in any order (qwen4-35b: xhigh, high, low, off), so a rank is never read
# from a template's listing.
_RUNG_DEPTH = {"off": 0, "minimal": 1, "low": 2, "medium": 3, "high": 4, "xhigh": 5, "max": 6}

#: What a row this door writes says about who called, and the word the daily
#: ceiling counts under. One constant for the writer and the counter: a quota
#: that summed a different word from the one `_record_peer_call` writes would
#: read zero forever.
PEER_CALLER_KIND = "peer"

#: The one refusal of the music door for a peer not admitted (section off, not
#: listed, or blocked): the same words whatever the reason (ADR-054 D7).
MUSIC_NOT_ALLOWED_TEXT = "Access denied: this node does not share music with you"
#: The music door's refusal while anything of the owner holds or waits for the card
#: (ADR-054 Amendment 2, Mike's call #76): at once, with no line, holder or alias named.
MUSIC_BUSY_TEXT = "the owner's GPU is busy, try again later"
#: A peer's second call while its first has not ended (ADR-054 Q1: one call per peer).
#: Another peer's call holding the card is answered with MUSIC_BUSY_TEXT (Amendment 2).
MUSIC_ONE_CALL_TEXT = "this node runs one music call of yours at a time, and your previous call has not ended"
#: The alias a served music call's usage row is written under, by call kind (ADR-054 D6).
MUSIC_CALL_ALIAS_PREFIX = "music:"
#: Why the peer's consumed row of a music call has no price (ADR-054 Q4: no tariff now). The
#: owner's served row is priced 0.0, as a call on its own card: zero is a price, null is unpriced.
MUSIC_UNPRICED_REASON = "music calls carry no tariff (ADR-054 Q4)"


class EffortRefused(ValueError):
    """A guest asked this node to think in a word its serving alias has no rung
    for. Its message lists the words the alias does know — the ones its menu row
    advertises — and reaches the guest as the inference error response, before
    any inference has run and before any usage row exists.
    """


class EngineUnavailable(RuntimeError):
    """The local engine behind the serving alias cannot take a peer now
    (ADR-044 point 9): answered `provider_unavailable`, never retried here.

    `code` is the refusal code it travels as: `provider_unavailable`, or
    `provider_loading` when the policy said the engine is loading
    (`StartingRefusal`) - the word that lets a guest agent wait for a load
    instead of failing (DPTP v1.9, Mike's call 2026-10-20)."""

    def __init__(self, message: str, code: str = REFUSAL_PROVIDER_UNAVAILABLE):
        super().__init__(message)
        self.code = code or REFUSAL_PROVIDER_UNAVAILABLE


def _engine_unavailable_cause(error: BaseException, strata: bool) -> bool:
    """Whether a failed peer call failed on the local engine being unavailable.

    For any local engine: the card is held by the other engine
    (`CardHeldError`, ADR-044 point 4, which a refusal of the card queue is too), it is
    stopping (`EngineDrainingError`, the card queue's rule 15), its pin is not installed and
    a peer's call does not fetch it (`PinNotInstalledError`), or the Strata supervisor
    refused the peer itself (`PeerCallRefused`, which `PeerStartRefused` is). For a Strata
    alias (`strata` true) also an HTTP 503 from its launcher. Read through the
    provider's `RuntimeError(...) from e` wrap and the router's above it."""
    from .managers.llama_server_supervisor import (
        CardHeldError, EngineDrainingError, InsufficientHostResourcesError, PinNotInstalledError,
    )
    from .managers.strata_supervisor import PeerCallRefused

    seen = error
    for _ in range(5):
        if seen is None:
            return False
        if isinstance(
            seen,
            (CardHeldError, EngineDrainingError, InsufficientHostResourcesError, PinNotInstalledError, PeerCallRefused),
        ):
            return True
        if strata:
            code = getattr(seen, "status_code", None)
            if code is None:
                code = getattr(getattr(seen, "response", None), "status_code", None)
            if code == 503:
                return True
        seen = seen.__cause__
    return False


def _insufficient_host_resources_cause(error: BaseException) -> Optional[BaseException]:
    """Return the pre-start `InsufficientHostResourcesError` behind `error`, or None."""
    from .managers.llama_server_supervisor import insufficient_host_resources_in

    return insufficient_host_resources_in(error)


def _taken_out_by_owner_cause(error: BaseException) -> bool:
    """Whether `error` was caused by the node owner taking the request out of the card queue."""
    from .managers.llama_server_supervisor import TakenOutOfTheCardQueue, engine_refusal_in

    refusal = engine_refusal_in(error)
    return isinstance(refusal, TakenOutOfTheCardQueue) and bool(getattr(refusal, "by_owner_in_map", False))


def _music_model_of(passport: Dict[str, Any]) -> Optional[str]:
    """The model a music call's usage row names: the backbone/model file the passport lists, else None."""
    models = passport.get("models") if isinstance(passport, dict) else None
    for item in models if isinstance(models, list) else []:
        if isinstance(item, dict) and item.get("role") in ("backbone", "model") and isinstance(item.get("file"), str):
            return item["file"][:128]
    return None


class _PeerLeft(Exception):
    """A peer's transcription whose guest disconnected before the card was its (ADR-052 L13
    point 3): nothing is loaded and no answer is sent."""


# The ACK wait's answer when the peer asked for its call again meanwhile: the delivery starts over.
_MUSIC_SEND_AGAIN = "send_again"


class _PeerCancelled(Exception):
    """A peer's music call it gave up (MUSIC_CALL_CANCEL): the engine's work for it stops and no
    answer is sent."""


class P2PCoordinator:
    """Coordinates P2P connection lifecycle, messaging, and request handling."""

    # Peer transcriptions dropped because the guest had gone by the grant (ADR-052 L13 point 3).
    transcription_answers_dropped = 0

    def __init__(self, service, ledger: Optional[NodeLedger] = None):
        """
        Initialize P2PCoordinator with reference to CoreService.

        Args:
            service: CoreService instance (provides access to managers, etc.)
            ledger: Where a served peer call's usage row goes; default is the
                node's own ledger
        """
        self.service = service
        self.p2p_manager = service.p2p_manager
        self.hub_client = service.hub_client
        self._ledger = ledger
        # One peer generation at a time on the shared alias. The full queue with
        # priorities and a remote-share cap is D4-β of ADR-040; this is the half
        # that keeps two peers from paging the resident model out between them.
        self._peer_inference_lock = asyncio.Semaphore(1)
        # The request ids being served right now, per peer: the guest mints the
        # id that keys the host's row and routes its chunks, so only the host
        # can see a reuse. Per peer, because two guests share no namespace.
        self._in_flight_requests: Dict[str, set] = {}
        # The default alias last said to be inferred from list order, so the
        # line is written once per value rather than once per request.
        self._inferred_default_logged: Optional[str] = None
        self._denial_collapser = RepeatCollapser()
        # Music capability requests this node sent, by (peer, request id): only the
        # peer asked may answer its own request (ADR-054 S1).
        self._pending_music_capabilities: Dict[tuple, asyncio.Future] = {}
        # ADR-054 S2, the owner's side: the request id of each peer's one call in flight, and the
        # ACK each sent output waits for, by (peer, request id).
        self._music_calls_in: Dict[str, str] = {}
        self._music_acks: Dict[tuple, asyncio.Future] = {}
        # The music calls served here that their peer may cancel, by (peer, request_id) (ADR-054 S3).
        self._music_call_cancels: Dict[tuple, asyncio.Event] = {}
        # The calls this process serves now, and those whose output is being delivered, each with
        # the event a repeat of its request sets to have it sent again from the start (S3).
        self._music_calls_served: set = set()
        self._music_delivering: Dict[tuple, asyncio.Event] = {}
        self._music_call_folder: Any = None
        # The peer's side: each call this node made, by (owner, request id): only the node asked
        # may answer, and its output is taken only as the answer to that request.
        self._music_calls_out: Dict[tuple, Dict[str, Any]] = {}

    def _get_denial_collapser(self) -> RepeatCollapser:
        collapser = self.__dict__.get("_denial_collapser")
        if collapser is None:
            collapser = RepeatCollapser()
            self._denial_collapser = collapser
        return collapser

    def flush_denial_collapser(self) -> List[Dict[str, Any]]:
        """Flush buffered repeated denial rows on shutdown."""
        return self._get_denial_collapser().flush_all()

    async def connect_via_uri(self, uri: str):
        """
        Connect to peer using dpc:// URI (Direct TLS).

        Supports local network and external IP connections.

        Args:
            uri: dpc:// URI with host, port, and node_id query parameter
        """
        from dpc_protocol.utils import parse_dpc_uri

        logger.info("Orchestrating direct connection to %s", uri)

        # Parse the URI to extract host, port, and node_id
        host, port, target_node_id = parse_dpc_uri(uri)

        # Use connect_directly from P2PManager
        await self.p2p_manager.connect_directly(host, port, target_node_id)

    async def connect_via_hub(self, node_id: str):
        """
        Connect to peer via Hub using WebRTC (with NAT traversal).

        Args:
            node_id: Target peer's node ID

        Raises:
            ConnectionError: If Hub is not connected
        """
        logger.info("Orchestrating WebRTC connection to %s via Hub", node_id)

        # Check if Hub is connected
        if not self.hub_client.websocket or self.hub_client.websocket.state != websockets.State.OPEN:
            raise ConnectionError("Not connected to Hub. Cannot establish WebRTC connection.")

        # Use WebRTC connection via Hub
        await self.p2p_manager.connect_via_hub(
            target_node_id=node_id,
            hub_client=self.hub_client
        )

    async def disconnect(self, node_id: str):
        """
        Disconnect from peer.

        Args:
            node_id: Peer's node ID to disconnect from
        """
        await self.p2p_manager.shutdown_peer_connection(node_id)

    async def test_port_connectivity(self, uri: str) -> dict:
        """
        Test port connectivity before attempting full connection.

        Args:
            uri: dpc:// URI with host, port, and node_id query parameter

        Returns:
            Dict with keys:
            - success (bool): Whether port is accessible
            - message (str): Diagnostic message
            - host (str): Target host
            - port (int): Target port
            - node_id (str): Target node ID
        """
        from dpc_protocol.utils import parse_dpc_uri

        # Parse the URI to extract host and port
        host, port, target_node_id = parse_dpc_uri(uri)

        # Test port connectivity
        success, message = await self.p2p_manager.test_port_connectivity(host, port)

        return {
            "success": success,
            "message": message,
            "host": host,
            "port": port,
            "node_id": target_node_id
        }

    async def send_message(self, target_node_id: str, text: str):
        """
        Send text message to connected peer.

        Args:
            target_node_id: Peer's node ID
            text: Message text

        Raises:
            Exception: If sending fails
        """
        logger.debug("Sending text message to %s (%d chars)", target_node_id, len(text or ""))

        message = {
            "command": "SEND_TEXT",
            "payload": {
                "text": text
            }
        }

        try:
            await self.p2p_manager.send_message_to_peer(target_node_id, message)
        except Exception as e:
            logger.error("Error sending message to %s: %s", target_node_id, e, exc_info=True)
            raise

    def get_connected_peers(self) -> List[str]:
        """
        Get list of connected peer node IDs.

        Returns:
            List of node IDs currently connected
        """
        return list(self.p2p_manager.peers.keys())

    async def broadcast_to_peers(self, message: dict):
        """
        Broadcast message to all connected peers.

        Used by ConsensusManager for votes and proposals.

        Args:
            message: Message dict to broadcast
        """
        for peer_id in self.get_connected_peers():
            try:
                await self.p2p_manager.send_message_to_peer(peer_id, message)
            except Exception as e:
                logger.warning("Failed to broadcast to %s: %s", peer_id, e)

    # ─────────────────────────────────────────────────────────────
    # Incoming P2P request handlers (Phase C Step 5 Batch 1)
    # ─────────────────────────────────────────────────────────────

    def _effort_for_peer(
        self, peer_id: str, requested: str, serving_alias: str,
    ) -> Optional[str]:
        """The rung a served call runs on: the guest's word under this node's cap,
        or, where the guest chose nothing, what this node's own configuration runs
        at. `EffortRefused` for a word the alias has no rung for.

        The vocabulary is the alias's own where its model named its words and the
        shared scale where it did not; `off` is the foot of every scale and is
        reachable wherever there is a scale at all — an alias whose provider sends
        no effort has none, and refuses every word including that one. A word the
        guest chose is sent to the provider; the host's own
        configured word is not, because the alias already holds it and what would
        travel from here is this node's normalisation of it — a downgrade on a
        vendor whose ladder has more words than ours.

        None is «no word describes this call», which is not `off`: an alias with no
        effort channel, or a configured ceiling this node cannot read, where the
        call runs at the host's default and nothing here knows its name.
        `GatewayServer._served_effort` is the same rule at the other door.

        What a guest that asks for nothing is served is
        `effective_reasoning_default`, the same helper the alias's menu row quotes
        as `reasoning_default` — so the rung the row promises is the rung the door
        serves. Until 2026-09-14 the two were separate sentences and disagreed:
        the row said `xhigh`, the template's default, while the door served the
        configured `low`.
        """
        from .providers.base import (
            REASONING_EFFORTS,
            REASONING_OFF,
            declared_reasoning_words,
            effective_reasoning_default,
        )

        provider = self._provider_for_alias(serving_alias)
        words, _template_default = declared_reasoning_words(provider)
        configured = self._configured_effort_for_alias(serving_alias)
        asked = (requested or "").strip()

        if not asked:
            rung = effective_reasoning_default(provider)
            if rung is None and configured:
                logger.info(
                    "Peer %s chose no reasoning effort; %s is configured as %r, which is not "
                    "a word this alias knows — serving this node's default, under no name",
                    peer_id, serving_alias, configured,
                )
            return rung

        if words is not None and not words:
            # An empty vocabulary is this alias saying it serves no effort at
            # all — `off` included, since a provider with no effort channel has
            # no way of saying no either.
            raise EffortRefused(
                f"This node serves '{serving_alias}' at no reasoning effort at all — its "
                f"provider sends none to its engine — so '{asked}' reaches nothing here; "
                "send the request without an effort"
            )

        wanted = self._rung_of(provider, asked)
        if wanted is None:
            known = ", ".join(words) if words else ", ".join((REASONING_OFF,) + REASONING_EFFORTS)
            source = "the words its own model named" if words else "the shared scale"
            raise EffortRefused(
                f"This node serves '{serving_alias}' at efforts {known} — {source} — and "
                f"'{asked}' reaches none of them; ask for one of those, or send the request "
                "without an effort"
            )

        if not configured:
            return wanted
        cap = self._rung_of(provider, configured)
        if cap is None:
            # A ceiling this node stated and cannot read back. Serving the
            # guest's wish would be fail-open, so the call takes the host's
            # default and the row names nothing rather than a word nobody applied.
            logger.info(
                "Peer %s asked for reasoning effort %s; %s is configured as %r, which is "
                "not a word this alias knows — serving this node's default rather than the "
                "peer's request", peer_id, wanted, serving_alias, configured,
            )
            return None

        served = self._lower_rung(wanted, cap, words)
        if served is None:
            logger.info(
                "Peer %s asked for reasoning effort %s and %s is capped at %s: the two sit "
                "on ladders this node cannot rank together — serving this node's default",
                peer_id, wanted, serving_alias, cap,
            )
            return None
        if served != wanted:
            logger.info(
                "Peer %s asked for reasoning effort %s; this node caps %s at %s, serving %s",
                peer_id, wanted, serving_alias, cap, served,
            )
        return served

    @staticmethod
    def _lower_rung(wanted: str, cap: str, words: Optional[List[str]]) -> Optional[str]:
        """The lower of two rungs, or None when the two cannot be ranked.

        Two words of the alias's own ladder are ranked by depth, never by the order
        the template lists them: both live templates list theirs deepest first
        (`xhigh, high, low, off`), and reading that as shallow-to-deep let a peer
        past this node's cap. Any two words of known depth rank the same way; the
        shared scale only for the rest. Neither: a ceiling this node cannot apply,
        which is not an open door.
        """
        from .providers.base import REASONING_EFFORTS, REASONING_OFF, normalize_reasoning_effort

        if words:
            ladder = {REASONING_OFF, *words}
            if wanted in ladder and cap in ladder and wanted in _RUNG_DEPTH and cap in _RUNG_DEPTH:
                return wanted if _RUNG_DEPTH[wanted] <= _RUNG_DEPTH[cap] else cap
        # Two words of known depth rank by depth here too: the shared scale folds
        # `xhigh` into `high`, which would let `xhigh` pass a `high` cap as a tie.
        if wanted in _RUNG_DEPTH and cap in _RUNG_DEPTH:
            return wanted if _RUNG_DEPTH[wanted] <= _RUNG_DEPTH[cap] else cap
        shared = (REASONING_OFF,) + REASONING_EFFORTS
        low, high = normalize_reasoning_effort(wanted), normalize_reasoning_effort(cap)
        if low is None or high is None:
            return None
        return wanted if shared.index(low) <= shared.index(high) else cap

    @staticmethod
    def _rung_of(provider: Any, word: str) -> Optional[str]:
        """The rung `word` names on this alias, or None when it names none.

        A provider whose ladder is its model's own answers for itself; the rest
        are the shared scale. An answer that is not a word is not an answer.
        """
        from .providers.base import normalize_reasoning_effort, reasoning_word_for

        if provider is None:
            return normalize_reasoning_effort(word)
        rung = reasoning_word_for(provider, word)
        return rung if isinstance(rung, str) and rung else None

    def _max_tokens_for_peer(
        self, peer_id: str, requested: Any, serving_alias: str,
    ) -> Optional[int]:
        """The answer length a served call asks its provider for: the guest's
        `max_tokens` lowered to the ceiling this alias's menu row states
        (`settings.max_output_tokens`, DPTP §3.5), or None, which sends nothing
        and serves the call at the alias's own ceiling, as before the field.

        None where the guest asked for nothing, and where the row states no
        ceiling: such a provider reads no per-call value, or reads one with no
        bound this node chose, and the guest's number is not what sets this
        node's spend. `ValueError` for a value that is not a positive whole
        number, refused before anything runs, as an unknown effort word is.
        """
        if requested is None:
            return None
        if isinstance(requested, bool) or not isinstance(requested, int) or requested <= 0:
            raise ValueError(
                f"max_tokens must be a positive whole number of tokens; {requested!r} is not one"
            )
        from .providers.base import positive_ceiling
        from .service import menu_settings_row

        ceiling = positive_ceiling(
            menu_settings_row(self._provider_for_alias(serving_alias)).get("max_output_tokens")
        )
        if ceiling is None:
            logger.info(
                "Peer %s asked for max_tokens %d; %s states no output ceiling, so the call "
                "runs at its own", peer_id, requested, serving_alias,
            )
            return None
        if requested > ceiling:
            logger.info(
                "Peer %s asked for max_tokens %d; %s is capped at %d", peer_id, requested,
                serving_alias, ceiling,
            )
        return min(requested, ceiling)

    def _provider_for_alias(self, alias: str) -> Optional[Any]:
        """The loaded provider behind an alias, or None. The registry is a dict or
        it is nothing: a stand-in answering every attribute would be read here as
        a model with a ladder."""
        manager = getattr(self.service, "llm_manager", None)
        providers = getattr(manager, "providers", None)
        return providers.get(alias) if isinstance(providers, dict) else None

    def _configured_effort_for_alias(self, alias: str) -> str:
        """The effort this node configured for the alias it serves peers from.

        Read off the built provider's own `config` (`AIProvider.__init__` keeps
        the providers.json entry there), because that is the only place the
        alias's configured effort exists at run time — there is no separate
        table of configs to consult.
        """
        config = self._provider_config(alias)
        return config.get("reasoning_effort") if config else None

    def _provider_config(self, alias: str) -> Optional[Dict[str, Any]]:
        """The providers.json entry of a loaded alias, or None when the alias
        is not loaded or its provider keeps no dict there."""
        config = getattr(self._provider_for_alias(alias), "config", None)
        return config if isinstance(config, dict) else None

    def _provider_type(self, alias: str) -> Optional[str]:
        """The provider `type` of a loaded alias — what `gateway.provider_types`
        reads for every alias, read here for the one the door serves."""
        config = self._provider_config(alias)
        return config.get("type") if config else None

    def _serving_lists(self) -> Any:
        """The two serving lists, classified the way the gateway classifies them.

        One classification for both doors (ADR-041 D5): the gateway's own
        object when this node has one. The listener is opt-in and the ceiling
        is not, so with no gateway the same predicate is asked of the firewall
        directly, over the registry reader this door already uses.

        Raises `ValueError` (`GatewayConfigError` is one) when the lists
        cannot be classified.
        """
        from .gateway import Gateway

        gateway = getattr(getattr(self.service, "gateway", None), "gateway", None)
        if isinstance(gateway, Gateway):
            return gateway.serving_lists()
        firewall = getattr(self.service, "firewall", None)
        providers = getattr(getattr(self.service, "llm_manager", None), "providers", None)
        aliases = providers if isinstance(providers, dict) else {}
        return firewall.classify_serving_lists({a: self._provider_type(a) for a in aliases})

    def _account_id_of(self) -> Dict[str, Optional[str]]:
        """Every loaded provider alias mapped to its vendor account id
        (`CoreService._provider_account_id`), for `guest_vendor_quota`'s
        account-siblings grouping. Local import: `service.py` imports this
        module at load time, so the reverse import must stay inside a
        function (the same pattern `_serving_lists` uses for `Gateway`)."""
        from .service import CoreService

        providers = getattr(getattr(self.service, "llm_manager", None), "providers", None)
        if not isinstance(providers, dict):
            return {}
        return {
            alias: CoreService._provider_account_id(alias, provider)
            for alias, provider in providers.items()
        }

    async def _guest_vendor_quota_refusal(
        self, peer_id: str, serving_alias: str,
    ) -> Optional[tuple]:
        """The guest ceiling on a subscription-billed vendor alias, in the
        vendor's own request/token units (ADR-041 D5, amendment 2026-09-29).

        Returns `None` to admit, or `(error text, code)` to refuse — the same
        shape `_vendor_quota_refusal`'s money check returns, so both slot into
        the same caller unchanged. Reads the provider's cached quota
        (`get_balance()`, which coalesces and caches — no extra HTTP request
        per call); a provider with no `get_balance` (no quota to read) admits
        untouched, since only a quota-capable provider can even report
        `billing_mode`.
        """
        provider = self._provider_for_alias(serving_alias)
        # P1a (live): "has get_balance" is not "can report billing_mode" —
        # every provider inherits a `get_balance` from the base class (it
        # raises NotImplementedError), and DeepSeek overrides it with a
        # balance that carries no billing_mode. A provider that cannot report
        # billing_mode is a wallet key: the existing spent_today money
        # ceiling is the whole answer, checked elsewhere, so it is admitted
        # here untouched rather than refused as "cannot be bounded".
        reports_billing_mode = getattr(provider, "reports_billing_mode", None)
        if not callable(reports_billing_mode) or not reports_billing_mode():
            return None
        get_balance = getattr(provider, "get_balance", None)
        if get_balance is None:
            return None
        try:
            balance = await get_balance()
        except Exception:
            logger.error(
                "Peer door: get_balance() failed for '%s'; the guest ceiling on it cannot be "
                "read", serving_alias, exc_info=True,
            )
            balance = {}
        billing_mode = (balance or {}).get("billing_mode")
        quota = (balance or {}).get("quota")
        firewall = getattr(self.service, "firewall", None)
        # P3, 2026-09-29: `guest_vendor_quota_refusal` calls
        # `NodeLedger.count_since`/`tokens_since`, which read ledger
        # partitions off disk synchronously (`rows_since` -> `open()`/`read`);
        # run off the event loop so a slow disk or a large partition does not
        # stall every other connection this node is serving at the same
        # moment. `asyncio.to_thread` takes the function and its kwargs
        # directly, so this awaits a thread rather than blocking in-loop.
        refusal = await asyncio.to_thread(
            guest_vendor_quota_refusal,
            alias=serving_alias,
            caller=peer_id,
            billing_mode=billing_mode,
            quota=quota,
            ledger=(self._ledger or default_ledger()),
            account_id_of=self._account_id_of(),
            request_quotas=getattr(firewall, "compute_vendor_request_quotas", {}) or {},
            token_quotas=getattr(firewall, "compute_vendor_token_quotas", {}) or {},
            owner_reserve=getattr(firewall, "compute_vendor_owner_reserve", {}) or {},
        )
        if refusal is None:
            return None
        return refusal["message"], refusal["code"], refusal.get("retry_after_sec")

    async def _vendor_quota_refusal(
        self, peer_id: str, serving_alias: str,
    ) -> tuple[Optional[str], Optional[tuple]]:
        """The alias's class, and why this peer may not be served it today.

        ADR-041 D5 on the peer door, the gateway's own policy: `owner_of` on
        the classified lists, and for a vendor alias the ceiling. Since
        2026-09-28 (Mike's call) a vendor alias reaches this door at all —
        before, `can_request_inference` admitted `serving_local` alone. The
        class is returned beside the refusal because the queue below reads it:
        a vendor alias does not wait for the card. A vendor alias is bounded by money —
        `compute.vendor_quotas`, per day and per caller, in the currency its
        provider bills in — summed from the
        rows `_record_peer_call` wrote under this peer's own name, so a
        restart changes nothing and one peer's spending never counts against
        another's. A local alias is bounded by the card, which is the queue
        below, and passes untouched. Lists that cannot be classified are
        refused: with the class unknown, «not a vendor alias» is a guess, and
        the wrong guess spends the host's money.

        Returns `(owner, refusal)`, one of:

        - `("vendor", None)` — a vendor alias under its ceiling: admit;
        - `("local", None)` or `(None, None)` — not a vendor alias (a local
          one, or one on neither list, which the gate has already refused):
          admit, and the card's queue bounds it;
        - `(None, (error text, model_not_found, None))` — an alias the lists name
          whose provider is absent from the registry (dropped, 2026-11-11);
        - `(owner, (error text, refusal code, retry_after_sec))` — refuse:
          `owner` is `"vendor"` for `unrated` and `insufficient_quota`, and
          None only for `misconfigured`, where the serving lists could not be
          classified. `retry_after_sec` is `None` except where a window reset
          or UTC midnight is known (ADR-041 D5, amendment 2026-09-29).

        On a subscription-billed vendor key, the money ceiling in
        `compute.vendor_quotas` never trips (its rows are
        `list_price_reference`, ADR-041 D3's amendment): a guest ceiling
        counted in the vendor's own request/token units and its daily-capacity
        gate (`_guest_vendor_quota_refusal`) is checked first and is the
        binding one on that key. Four refusals under one word
        (`insufficient_quota`) plus two others, because only the ceilings and
        the daily gate refill by themselves.
        """
        from dpc_protocol.protocol import (
            REFUSAL_INSUFFICIENT_QUOTA,
            REFUSAL_MISCONFIGURED,
            REFUSAL_MODEL_NOT_FOUND,
            REFUSAL_UNRATED,
        )
        from .dpc_agent.pricing import vendor_ceiling_currency

        try:
            lists = self._serving_lists()
        except ValueError as e:
            return None, (
                f"This node cannot serve '{serving_alias}': its compute serving lists are "
                f"refused as a configuration error ({e}), and an alias whose class is unknown "
                "is not served",
                REFUSAL_MISCONFIGURED,
                None,
            )
        owner = lists.owner_of(serving_alias) if isinstance(lists, ServingLists) else None
        if isinstance(lists, ServingLists) and any(a == serving_alias for _, a in lists.absent):
            # Listed, but its provider left providers.json: dropped from the lists
            # at classification, so it is not on the menu (ADR-041 D5, 2026-11-11).
            return None, (
                f"This node does not serve '{serving_alias}': its provider is no longer configured",
                REFUSAL_MODEL_NOT_FOUND,
                None,
            )
        if owner != "vendor":
            return owner, None
        model = (self._provider_config(serving_alias) or {}).get("model")
        currency = vendor_ceiling_currency(serving_alias, self._provider_for_alias(serving_alias))
        # No WARNING of its own: `handle_inference_request` logs every refusal
        # this returns, with this text in it, and one event deserves one line.
        if currency is None:
            return owner, (
                f"This node cannot serve '{serving_alias}': it is a vendor alias and this node "
                f"has no rate for it (model {model!r}), so what a call spends cannot be counted "
                "against the daily ceiling in compute.vendor_quotas — an unpriced alias is "
                "refused rather than served against a ceiling that would read zero for ever",
                REFUSAL_UNRATED,
                None,
            )
        # The guest ceiling in the vendor's own units (ADR-041 D5, amendment
        # 2026-09-29): binding on a subscription key, where the money check
        # below never trips. Checked before the money ceiling so a
        # subscription key's real scarcity — requests and the daily-capacity
        # gate — is what a guest is told it hit.
        guest_refusal = await self._guest_vendor_quota_refusal(peer_id, serving_alias)
        if guest_refusal is not None:
            return owner, guest_refusal
        # A vendor alias with no ceiling is refused when the rules are read, so
        # a missing one here is absent rather than unlimited.
        quota = float(lists.quotas.get(serving_alias) or 0.0)
        spent = (self._ledger or default_ledger()).spent_today(
            serving_alias, caller=peer_id, caller_kind=PEER_CALLER_KIND, currency=currency,
        )
        # The call that crosses the line is served, and it is not the only one:
        # this check reads rows `_record_peer_call` writes *after* a call
        # returns, a vendor call takes no queue, and `_in_flight_requests` is
        # keyed by request_id, so every call this peer has in flight at once
        # passes on the same `spent`. The overrun is as many calls as the guest
        # opens in parallel, each as long as streaming makes it; nothing at
        # this door bounds that today
        # (A-VENDOR-KEY-HAS-NO-PARALLEL-CAP-SO-GUESTS-CAN-EXHAUST-THE-VENDORS-LIMIT-AND-OVERRUN-THE-CEILING).
        # A per-call ceiling is a separate half and is not decided (ADR-041 D5, open).
        if spent < quota:
            return owner, None
        return owner, (
            f"This node serves '{serving_alias}' behind a daily ceiling and yours is spent: "
            f"{spent:.4f} {currency} of {quota:.2f} {currency} today (compute.vendor_quotas, "
            "per caller); it is "
            "served again after midnight UTC",
            REFUSAL_INSUFFICIENT_QUOTA,
            None,
        )

    def _tariff_for_call(
        self, serving_alias: str, peer_id: str, started_at: datetime,
    ) -> Optional[AppliedTariff]:
        """What this peer is charged for this alias at this moment, or None.

        None is «nothing declared» — the v1 gift — and so is a firewall that
        cannot answer: a tariff that fails to resolve must not turn a served
        answer into a refusal, and an unpriced row is the honest record of it.
        """
        firewall = getattr(self.service, "firewall", None)
        try:
            return firewall.tariff_for(
                serving_alias, peer_id=peer_id, at=started_at,
                provider=self._provider_for_alias(serving_alias),
            )
        except Exception:
            logger.error(
                "The tariff for %s served to %s could not be resolved; the call is recorded "
                "as unpriced", serving_alias, peer_id, exc_info=True,
            )
            return None

    def _record_peer_call(
        self,
        *,
        peer_id: str,
        request_id: str,
        serving_alias: str,
        result: Dict[str, Any],
        model: Optional[str],
        started_at: datetime,
        duration_s: float,
        served_effort: Optional[str] = None,
    ) -> tuple[str, Optional[AppliedTariff], Optional[float]]:
        """Price a served call once, at the moment it was made, and write its
        usage row under the peer's name (ADR-041 D3), naming the effort it ran
        at and whether the transport proved the name the row is written under.

        Two prices, and only one of them leaves this node. `cost_amount` is
        what the call cost us — the provider's own price where it gave one, a
        vendor's per-token price by its type, or zero for our own card — and
        stays on this row. The owner's tariff is what the guest is charged, is
        resolved for this peer at `started_at`, and travels: returned here as
        `(billing, tariff, tariff_amount)` for the response to carry.

        A row that cannot be built is logged and does not fail the answer: the
        tokens have already been generated and paid for.
        """
        from .dpc_agent.pricing import price_call
        from .p2p_manager import peer_proof

        proved, connection_type = peer_proof(getattr(self.p2p_manager, "peers", None), peer_id)
        price = price_call(
            provider_type=self._provider_type(serving_alias),
            alias=serving_alias, model=model,
            prompt_tokens=result.get("prompt_tokens"), completion_tokens=result.get("response_tokens"),
            reported=result, at=started_at,
        )
        billing = price.pop("billing")
        output_includes_thinking = result.get("output_includes_thinking", "unknown")
        tariff = self._tariff_for_call(serving_alias, peer_id, started_at)
        tariff_amount = tariff_amount_for(
            prompt_tokens=result.get("prompt_tokens"),
            completion_tokens=result.get("response_tokens"),
            thinking_tokens=result.get("thinking_tokens"),
            output_includes_thinking=output_includes_thinking,
            tariff_in=tariff.in_per_1m if tariff else None,
            tariff_out=tariff.out_per_1m if tariff else None,
        )
        try:
            row = usage_row(
                request_id=request_id,
                caller=peer_id,
                caller_kind=PEER_CALLER_KIND,
                alias=serving_alias,
                model=model,
                route="local",
                prompt_tokens=result.get("prompt_tokens"),
                completion_tokens=result.get("response_tokens"),
                thinking_tokens=result.get("thinking_tokens"),
                counts_source=result.get("counts_source", "ours"),
                output_includes_thinking=output_includes_thinking,
                thinking_source=result.get("thinking_source"),
                served_effort=served_effort,
                peer_proved=proved,
                peer_connection_type=connection_type,
                started_at=started_at,
                duration_s=duration_s,
                billing=billing,
                **price,
                tariff_in=tariff.in_per_1m if tariff else None,
                tariff_out=tariff.out_per_1m if tariff else None,
                tariff_currency=tariff.currency if tariff else None,
                tariff_at=tariff.at if tariff else None,
                tariff_amount=tariff_amount,
                # The engine's word on the call, as `llm_manager` read it from
                # the provider's usage; only `finish_reason` goes on the wire.
                **{name: result.get(name) for name in ENGINE_FIELDS},
                # The `llm_manager` dict: `query` has no `tool_calls` key (null),
                # `query_messages` always has the list it parsed.
                **response_counts(result.get("response"), result.get("tool_calls")),
            )
        except Exception:
            logger.error(
                "Usage row for peer %s request %s was not built", peer_id, request_id, exc_info=True
            )
            return billing, tariff, tariff_amount
        (self._ledger or default_ledger()).append(row)
        return billing, tariff, tariff_amount

    async def _refuse_unproved_peer(
        self, peer_id: str, request_id: str, *, door: str, build_response,
    ) -> bool:
        """Refuse a peer whose key the transport has not proved (ADR-041 D2).

        Returns True when refused (the caller must return before reading any
        firewall rule, alias, or provider); False when `peer_proof` confirms
        the peer's key was proved on direct TLS.
        """
        from .p2p_manager import peer_proof

        proved, connection_type = peer_proof(getattr(self.p2p_manager, "peers", None), peer_id)
        if proved is True:
            return False
        over = "no connection of record" if connection_type is None else repr(connection_type)
        logger.warning(
            "Peer %s refused for %s: the request arrived over %s, and the peer's "
            "key is proved only on direct TLS (ADR-041 D2)", peer_id, door, over,
        )
        self._get_denial_collapser().record_and_log(
            logger,
            level=logging.WARNING,
            who=peer_id,
            surface="p2p",
            action=f"refuse_unproved_{door}",
            target=door,
            correlation_id=request_id,
            outcome="denied",
            reason="identity_unproved",
            meta={"connection_type": connection_type},
        )
        error_response = build_response(
            request_id=request_id,
            error=(
                f"This node serves peer {door} only over a connection whose key is "
                "proved — direct TLS, where the peer's key has been proved (ADR-041 D2). "
                f"This request arrived over {over}."
            ),
            code=REFUSAL_IDENTITY_UNPROVED,
        )
        try:
            await self.p2p_manager.send_message_to_peer(peer_id, error_response)
        except Exception as e:
            logger.error("Error sending %s error response to %s: %s", door, peer_id, e, exc_info=True)
        return True

    async def handle_inference_request(
        self, peer_id: str, request_id: str, prompt: str, model: str = None,
        provider: str = None, images: list = None, reasoning_effort: str = None,
        messages: list = None, system: Any = None, tools: list = None,
        stream: bool = False, max_tokens: Any = None,
    ):
        """Handle incoming remote inference request from a peer.

        `messages`, `system`, `tools` and `stream` are the DPTP v1.7 half: with
        `messages` the call goes to `query_messages`, which sees the turns
        un-flattened and can call tools and stream; without it the flattened
        `prompt` takes `query`, as every released guest's request does. Image
        blocks standing in `messages` go with the turns to `query_messages`,
        tools or not — the one path that carries images beside tools, and the
        one this node's menu row answers for in `serves_images_with_tools`.
        The flat `images` field keeps `query`, the vision entry point, which
        holds no tools: beside `tools` it is refused with `tools_unsupported`
        rather than answered without them, and without tools it is served from
        the prompt as every older guest's request always was.

        None of this is read before the gates below have passed, and a refused
        call emits no chunk.

        `max_tokens` (DPTP v1.14) is the longest answer the guest asked for,
        lowered to this alias's stated ceiling (`_max_tokens_for_peer`). It
        reaches the provider on the `query` door only: `query_messages` takes
        no per-call length, so a conversation is served at the alias's ceiling.
        """
        from dpc_protocol.protocol import (
            REFUSAL_INVALID_VALUE,
            REFUSAL_MODEL_NOT_FOUND,
            REFUSAL_NOT_ALLOWED,
            REFUSAL_ONWARD_SHARING_REFUSED,
            REFUSAL_TOOLS_UNSUPPORTED,
            create_remote_inference_chunk,
            create_remote_inference_response,
        )

        # Counted, never quoted: the flat field and the blocks in the turns are
        # one number, because either is a picture this call carries.
        from .providers.base import image_blocks_in_turns

        images_in_turns = image_blocks_in_turns(messages)
        image_count = len(images or []) + images_in_turns
        tool_count = len(tools or [])
        logger.debug(
            "Handling inference request from %s (request_id: %s, images=%d tools=%d)",
            peer_id, request_id, image_count, tool_count,
        )

        # Identity before every other gate (ADR-041 D2).
        if await self._refuse_unproved_peer(
            peer_id, request_id, door="inference", build_response=create_remote_inference_response,
        ):
            return

        # The alias the peer named is evidence for the gate, never an instruction
        # to the router (ADR-040 D4-0).
        if not self.service.firewall.can_request_inference(peer_id, model, provider=provider):
            denied_for = " for model {}".format(model) if model else ""
            denied_for += " via provider {}".format(provider) if provider else ""
            logger.warning("Access denied: %s cannot request inference%s", peer_id, denied_for)
            error_response = create_remote_inference_response(
                request_id=request_id,
                error="Access denied: You are not authorized to request inference" + denied_for,
                code=REFUSAL_NOT_ALLOWED,
            )
            try:
                await self.p2p_manager.send_message_to_peer(peer_id, error_response)
            except Exception as e:
                logger.error("Error sending inference error response to %s: %s", peer_id, e, exc_info=True)
            return

        # What this node serves peers from is the host's choice and nobody else's.
        # Unset means we serve nobody: refused out loud, rather than falling back
        # to whatever the router would have picked — which on a box with a paid
        # default_provider means the host pays for a stranger's tokens.
        # Since 2026-09-18 every alias in compute.serving_local is served
        # (Mike's call, ADR-041 amendment), so a peer that names one gets that
        # one — the gate above has already refused any alias not on the list,
        # which is why the name may be trusted here. Since 2026-09-28 the
        # vendor list is served the same way (Mike's call, ADR-041 D5
        # amendment). A request naming none falls to the first local entry, as
        # it always did, and never to a vendor alias: a guest that chose
        # nothing is not sent to a vendor on this node's key.
        serving_alias = provider or self.service.firewall.compute_serving_alias
        if not provider and serving_alias:
            self._note_inferred_default(serving_alias)
        if not serving_alias:
            logger.warning(
                "Peer inference refused for %s: this node designates no compute.serving_alias", peer_id
            )
            error_response = create_remote_inference_response(
                request_id=request_id,
                error="This node shares no compute: no serving alias is configured",
                # The guest named a model this node does not serve — here because
                # it serves none at all. One word for «not on the menu», whether
                # the menu is empty or the alias is simply not on it.
                code=REFUSAL_MODEL_NOT_FOUND,
            )
            try:
                await self.p2p_manager.send_message_to_peer(peer_id, error_response)
            except Exception as e:
                logger.error("Error sending inference error response to %s: %s", peer_id, e, exc_info=True)
            return

        # What is shared is not shared onward (ADR-041 D7 part 1). The gateway
        # classifies its lists against the registry on every request; the rules
        # loader cannot, because no registry exists when they are parsed, so
        # this door asks the same predicate here, before the router and before
        # any usage row: an alias that is somebody else's model is not served.
        # The key is the list the alias stands on, so the sentence names the
        # list the owner has to edit. It is read from the raw list, not from
        # `_serving_lists().owner_of`: classification raises on this very
        # predicate, so the classified owner is None exactly when this refusal
        # applies. Membership is unambiguous — an alias on both lists is
        # refused when the rules are read.
        vendor_list = getattr(self.service.firewall, "compute_serving_vendor", None) or ()
        list_key = SERVING_VENDOR_KEY if serving_alias in vendor_list else SERVING_LOCAL_KEY
        refusal = onward_sharing_refusal(list_key, serving_alias, self._provider_type(serving_alias))
        if refusal:
            logger.warning("Peer inference refused for %s: %s", peer_id, refusal)
            error_response = create_remote_inference_response(
                request_id=request_id,
                error=f"This node cannot serve '{serving_alias}' to a peer: {refusal}",
                code=REFUSAL_ONWARD_SHARING_REFUSED,
            )
            try:
                await self.p2p_manager.send_message_to_peer(peer_id, error_response)
            except Exception as e:
                logger.error("Error sending inference error response to %s: %s", peer_id, e, exc_info=True)
            return

        # Money, before the queue and before anything runs: what this peer has
        # already spent on a vendor alias today is read from the ledger and
        # weighed against its ceiling. Nothing is written — a refused call is
        # not a call — and the guest learns only that its own ceiling is spent.
        # What is read is finished calls only: calls still running are not in
        # it, so parallel calls overrun the ceiling (see `_vendor_quota_refusal`).
        owner, quota_refusal = await self._vendor_quota_refusal(peer_id, serving_alias)
        if quota_refusal:
            error_text, code, retry_after_sec = quota_refusal
            logger.warning("Peer inference refused for %s: %s", peer_id, error_text)
            error_response = create_remote_inference_response(
                request_id=request_id, error=error_text, code=code or None,
                retry_after_sec=retry_after_sec,
            )
            try:
                await self.p2p_manager.send_message_to_peer(peer_id, error_response)
            except Exception as e:
                logger.error("Error sending inference error response to %s: %s", peer_id, e, exc_info=True)
            return

        # Before the call and before any row: a word this alias has no rung for
        # is answered with the words it has, not served at whatever the model
        # would have done with silence.
        try:
            served_effort = self._effort_for_peer(peer_id, reasoning_effort, serving_alias)
        except EffortRefused as refusal:
            logger.warning("Peer inference refused for %s: %s", peer_id, refusal)
            # The guest's own request is what is wrong — a word, not this node's
            # door — so the code says so and its gateway answers 400 rather than
            # blaming the host for a bad gateway.
            error_response = create_remote_inference_response(
                request_id=request_id, error=str(refusal), code=REFUSAL_INVALID_VALUE,
            )
            try:
                await self.p2p_manager.send_message_to_peer(peer_id, error_response)
            except Exception as e:
                logger.error("Error sending inference error response to %s: %s", peer_id, e, exc_info=True)
            return

        # The answer length, refused before any row when it is not a number of
        # tokens; the guest's request is what is wrong, as with an effort word.
        try:
            served_max_tokens = self._max_tokens_for_peer(peer_id, max_tokens, serving_alias)
        except ValueError as refusal:
            logger.warning("Peer inference refused for %s: %s", peer_id, refusal)
            error_response = create_remote_inference_response(
                request_id=request_id, error=str(refusal), code=REFUSAL_INVALID_VALUE,
            )
            try:
                await self.p2p_manager.send_message_to_peer(peer_id, error_response)
            except Exception as e:
                logger.error("Error sending inference error response to %s: %s", peer_id, e, exc_info=True)
            return

        # Tools the serving alias has no path for: the guest's own request, and
        # the gate that means `tools_unsupported`. The flat `images` field
        # reaches `query`, whose vision entry point holds no tools, so beside
        # tools it is refused here rather than answered without them; images
        # beside tools travel in the turns. For the turns the predicate is
        # `entry_point_for`'s own, asked with the images they hold — the one
        # `query_messages` asks before the call and the menu row states.
        from .llm_manager import entry_point_for

        refused = None
        if tools and images:
            refused = (
                f"The request carries {len(images)} image(s) on the images field and "
                f"{len(tools)} tool(s): that field reaches this node's vision entry point, which "
                "takes no tools. Images beside tools must travel in the turns, as image blocks "
                "in messages, to an alias whose menu row says serves_images_with_tools."
            )
        elif tools and messages and entry_point_for(
            self._provider_for_alias(serving_alias), tools=True, streaming=stream,
            images=images_in_turns > 0,
        )[1] is None:
            if images_in_turns:
                refused = (
                    f"This node's serving alias '{serving_alias}' cannot take the "
                    f"{images_in_turns} image(s) in these turns beside {len(tools)} tool(s): it "
                    "has no native tool-calling path, or it cannot see. Send the request without "
                    "one of them, or to an alias whose menu row says serves_images_with_tools."
                )
            else:
                refused = (
                    f"This node's serving alias '{serving_alias}' has no native tool-calling path, "
                    f"and {len(tools)} tool(s) were asked for. Send the request without tools, or to "
                    "a node whose serving alias implements generate_with_tools."
                )
        if refused:
            logger.warning("Peer inference refused for %s: %s", peer_id, refused)
            error_response = create_remote_inference_response(
                request_id=request_id, error=refused, code=REFUSAL_TOOLS_UNSUPPORTED,
            )
            try:
                await self.p2p_manager.send_message_to_peer(peer_id, error_response)
            except Exception as e:
                logger.error("Error sending inference error response to %s: %s", peer_id, e, exc_info=True)
            return

        # An id reused while its first call is still running would cross two
        # chunk streams and collapse two rows onto one, so it is refused before
        # the queue and before any row
        # (THE-GUEST-CHOOSES-THE-REQUEST-ID-THAT-JOINS-ITS-ROW-TO-THE-HOSTS-AND-
        # THE-HOST-NEVER-CHECKS-IT). Released in the `finally` below, so the same
        # id serves again once this call has answered.
        in_flight = self._in_flight_requests.setdefault(peer_id, set())
        if request_id in in_flight:
            refused = (
                f"request_id {request_id!r} is already in flight from this peer: the id keys the "
                "usage row of the call and routes its chunks, and two calls under one id would "
                "cross them. Send a new request_id, or wait for the first answer."
            )
            logger.warning("Peer inference refused for %s: %s", peer_id, refused)
            error_response = create_remote_inference_response(
                request_id=request_id, error=refused, code=REFUSAL_INVALID_VALUE,
            )
            try:
                await self.p2p_manager.send_message_to_peer(peer_id, error_response)
            except Exception as e:
                logger.error("Error sending inference error response to %s: %s", peer_id, e, exc_info=True)
            return
        if request_id:
            in_flight.add(request_id)

        try:
            logger.info("Running inference for %s (requested model: %s, requested provider: %s, serving alias: %s)",
                        peer_id, model or 'default', provider or 'default', serving_alias)

            # Only a word the guest chose travels to the provider: this node's
            # own configured effort is already inside the alias.
            query_kwargs = (
                {"reasoning_effort": served_effort}
                if served_effort and (reasoning_effort or "").strip() else {}
            )

            seq = 0
            # This runs in a task of its own (`p2p_manager` gives every frame one).
            this_request = asyncio.current_task()
            guest_gone = False
            seen_text: List[str] = []
            seen_reasoning: List[str] = []

            async def reasoning_seen(text: str, _conversation_id: Any = None) -> None:
                seen_reasoning.append(text)

            async def send_chunk(text: str, _conversation_id: Any = None) -> None:
                # Inside the provider's stream, where a dead connection's OSError
                # reads as the engine's and is retried. No frame can tell the host
                # a guest has stopped reading; a failed send can, so the call ends
                # here with its lock and card let go, and is counted below
                # (ADR-041 D4, amendment 2026-11-04).
                nonlocal seq, guest_gone
                if not text or guest_gone:
                    return
                seen_text.append(text)
                try:
                    await self.p2p_manager.send_message_to_peer(
                        peer_id, create_remote_inference_chunk(request_id, seq, text)
                    )
                except OSError as e:
                    guest_gone = True
                    logger.info(
                        "Peer %s is gone from request %s (%s): the call ends here and is not "
                        "generated again", peer_id, request_id, e,
                    )
                    this_request.cancel()
                    return
                seq += 1

            # Money bounds a vendor alias, not the card: no queue, as on the
            # gateway's route (ADR-041 D5). A local alias waits for the card
            # as before, and so does anything the lists did not class.
            queue = (
                contextlib.nullcontext() if owner == "vendor" else self._peer_inference_lock
            )
            from .managers.llama_server_supervisor import in_the_slot_queue, note_caller_call, runs_on_a_local_engine
            from .managers.strata_supervisor import serving_a_peer

            # The peer's place in the slot queue comes before the semaphore, which the gateway shares:
            # whoever sits on it holds its slot and waits for nothing behind it (ADR-044, amendment
            # 2026-11-17, the slot queue, point 8). Its deadline counts from here.
            slot_place = (
                contextlib.nullcontext() if owner == "vendor"
                else in_the_slot_queue(self._provider_for_alias(serving_alias), peer_id=peer_id)
            )
            async with slot_place, queue:
                # The engine's own state, asked after the wait and right before
                # the call, so what was true when the peer queued is not what
                # decides (ADR-044 point 9). Refused before any row.
                engine_refusal = await self._local_engine_refusal(serving_alias, peer_id)
                if engine_refusal:
                    raise EngineUnavailable(
                        engine_refusal,
                        code=getattr(engine_refusal, "refusal_code", REFUSAL_PROVIDER_UNAVAILABLE),
                    )
                # Clocked inside the lock: the wait is not part of the call, and
                # the price depends on the hour the call is made (ADR-041 D3).
                started_at = datetime.now(timezone.utc)
                clock = time.monotonic()
                # The turns, image blocks and all, take `query_messages`; only
                # the flat `images` field keeps `query`, and beside tools that
                # field was refused above, so no tool is dropped on this branch.
                # Marked as a peer's call: a Strata launcher that is down is not
                # started for it, its failure is not retried, and it goes out
                # with checkpointing off unless guest_conversation_cache is on
                # and the cache has room (ADR-044 amendment 2026-11-13). The owner does not queue
                # behind this lock; the engine serves one request at a time.
                try:
                    with serving_a_peer(peer_id):
                        if messages and not images:
                            result = await self.service.llm_manager.query_messages(
                                messages, system=system or "", tools=tools or None,
                                on_chunk=send_chunk if stream else None,
                                provider_alias=serving_alias, return_metadata=True,
                                **({"on_reasoning": reasoning_seen} if stream else {}),
                                **query_kwargs,
                            )
                        else:
                            result = await self.service.llm_manager.query(
                                prompt, provider_alias=serving_alias, images=images,
                                return_metadata=True, **query_kwargs,
                                **({"max_tokens": served_max_tokens} if served_max_tokens else {}),
                            )
                except asyncio.CancelledError:
                    # The guest's ceiling is summed from rows: a call it can walk away
                    # from unrecorded is a call it gets free.
                    if guest_gone:
                        try:
                            estimate = await self.service.llm_manager.estimated_usage(
                                serving_alias, prompt, "".join(seen_text), "".join(seen_reasoning),
                            )
                            self._record_peer_call(
                                peer_id=peer_id, request_id=request_id, serving_alias=serving_alias,
                                result=estimate, model=estimate.get("model"), started_at=started_at,
                                duration_s=time.monotonic() - clock, served_effort=served_effort,
                            )
                        except Exception:
                            logger.error("Usage row for request %s of the gone peer %s was not built",
                                         request_id, peer_id, exc_info=True)
                    raise
                # A served call, the one that leaves a row below, opens or renews this
                # peer's window on a local alias (ADR-044, the card queue, rule 6). A refused
                # or failed one does not, and neither does a vendor's: it has no card.
                if runs_on_a_local_engine(self._provider_for_alias(serving_alias)):
                    note_caller_call(serving_alias, peer_id)
            duration_s = time.monotonic() - clock
            logger.info("Inference completed successfully for %s", peer_id)

            actual_model = result.get("model", model)
            # What the door decided to serve is a claim about the alias; what
            # the provider reports is the rung its entry point ran. The guest
            # and both rows get the second where there is one.
            ran_effort = result.get("provider_served_effort") or served_effort
            billing, tariff, tariff_amount = self._record_peer_call(
                peer_id=peer_id, request_id=request_id, serving_alias=serving_alias,
                result=result, model=actual_model, started_at=started_at,
                duration_s=duration_s, served_effort=ran_effort,
            )
            # The usage row above is the record of this call (ADR-041 D3): a
            # peer's request belongs to no agent, so no events.jsonl carries it,
            # and on a paid alias the vendor's own usage line lands in the
            # owner's burn series wearing nobody's name. This line is a log line.
            # `counts` says whose numbers these are, because the two differ by
            # more than rounding: an engine counts the template and the image,
            # our own recount sees the visible text alone.
            logger.info(
                "Peer inference served: peer=%s alias=%s model=%s effort=%s "
                "images=%d tools=%d prompt_tokens=%s response_tokens=%s counts=%s",
                peer_id, serving_alias, actual_model, ran_effort or "unnamed",
                image_count, tool_count,
                result.get("prompt_tokens"), result.get("response_tokens"),
                result.get("counts_source", "ours"),
            )
            success_response = create_remote_inference_response(
                request_id=request_id,
                response=result["response"],
                tokens_used=result.get("tokens_used"),
                prompt_tokens=result.get("prompt_tokens"),
                response_tokens=result.get("response_tokens"),
                # Optional on the wire; 0 here is "nobody knows", not a size.
                model_max_tokens=result.get("model_max_tokens") or None,
                model=actual_model,
                provider=result.get("provider"),
                thinking=result.get("thinking"),
                thinking_tokens=result.get("thinking_tokens"),
                tariff_in=tariff.in_per_1m if tariff else None,
                tariff_out=tariff.out_per_1m if tariff else None,
                tariff_currency=tariff.currency if tariff else None,
                tariff_at=tariff.at.isoformat() if tariff else None,
                tariff_amount=tariff_amount,
                billing=billing,
                output_includes_thinking=result.get("output_includes_thinking"),
                # Where that count came from, so the guest can tell an engine's
                # split from an estimate made over the reasoning text.
                thinking_source=result.get("thinking_source"),
                # The rung this call ran on, asked for or not: the guest's only
                # way to check the depth it paid for against the depth it asked for.
                served_effort=ran_effort,
                # The calls the model made, already `tool_use` blocks, and the
                # word its provider stopped on. On the prompt path the calls are
                # empty and the word is the provider's last usage, or None.
                tool_calls=result.get("tool_calls"),
                finish_reason=result.get("finish_reason"),
            )
            await self.p2p_manager.send_message_to_peer(peer_id, success_response)
            logger.debug("Sent inference result to %s", peer_id)

        except EngineUnavailable as e:
            # A guest agent asks again every few seconds while the engine
            # loads (`provider_loading`, DPTP v1.9), so that refusal is
            # routine, not a warning.
            level = logging.INFO if e.code == REFUSAL_PROVIDER_LOADING else logging.WARNING
            logger.log(level, "Peer inference refused for %s: %s", peer_id, e)
            await self._send_engine_unavailable(peer_id, request_id, str(e), code=e.code)
        except Exception as e:
            host_res = _insufficient_host_resources_cause(e)
            if host_res is not None:
                # Host RAM/commit/CPU threshold refusal: keep exact MiB and threshold
                # names in the host owner's log only, and give the peer a machine-readable
                # non-retryable code with a generic explanation.
                logger.warning("Peer inference for %s refused by host pre-start resource threshold: %s", peer_id, host_res)
                await self._send_engine_unavailable(
                    peer_id,
                    request_id,
                    f"This node does not currently have enough free host resources to start '{serving_alias}' "
                    "(host owner threshold setting; retrying will not resolve it).",
                    code=REFUSAL_INSUFFICIENT_HOST_RESOURCES,
                )
                return
            if _taken_out_by_owner_cause(e):
                logger.info("Peer inference for %s taken out of GPU card queue by owner", peer_id)
                await self._send_engine_unavailable(
                    peer_id,
                    request_id,
                    "This node's owner took the request out of the GPU card queue; try again later.",
                    code=REFUSAL_PROVIDER_UNAVAILABLE,
                )
                return
            if _engine_unavailable_cause(e, strata=self._serves_from_strata(serving_alias)):
                # The other engine holds the card (any local alias), or Strata
                # refused the peer, went down or answered 503 under the call:
                # the same word as the gate above, and not retried (ADR-044
                # points 4 and 9). Without it the guest would read a 502.
                logger.warning("Peer inference for %s met an unavailable engine: %s", peer_id, e)
                await self._send_engine_unavailable(
                    peer_id, request_id,
                    f"This node's engine for '{serving_alias}' is unavailable: {e}",
                )
                return
            logger.error("Inference failed for %s: %s", peer_id, e, exc_info=True)
            # No code: whatever failed in here failed on this node's side, and the
            # guest's gateway reads an absent word as 502. The two words that blame
            # the guest are set at the gates that mean them, because an exception's
            # type says nothing about whose fault it was - a provider's own
            # validation raises `ValueError` too.
            error_response = create_remote_inference_response(
                request_id=request_id, error=str(e),
            )
            try:
                await self.p2p_manager.send_message_to_peer(peer_id, error_response)
            except Exception as send_err:
                logger.error("Error sending inference error response to %s: %s", peer_id, send_err, exc_info=True)
        finally:
            in_flight.discard(request_id)
            if not in_flight:
                self._in_flight_requests.pop(peer_id, None)

    def _note_inferred_default(self, alias: str) -> None:
        """Say once that a request naming no alias got the first local entry by
        list order, because no explicit `compute.serving_alias` names one
        (ADR-044 point 9: with two local engines the order is not a choice)."""
        firewall = self.service.firewall
        if getattr(firewall, "compute_serving_default", None):
            return
        local = getattr(firewall, "compute_serving_local", None)
        if not isinstance(local, list) or len(local) < 2:
            return
        if self._inferred_default_logged == alias:
            return
        self._inferred_default_logged = alias
        logger.warning(
            "A peer request named no alias and was served '%s', the first of compute.serving_local "
            "%s by list order: no compute.serving_alias names the default. Choose it in Inference "
            "Sharing (or set compute.serving_alias in privacy_rules.json).",
            alias, local,
        )

    def _serves_from_strata(self, alias: str) -> bool:
        from .providers.strata_provider import StrataProvider

        return isinstance(self._provider_for_alias(alias), StrataProvider)

    async def _local_engine_refusal(self, alias: str, peer_id: Optional[str] = None) -> Optional[str]:
        """Why the local engine behind `alias` cannot take a peer now, or None.

        Only a Strata alias has a policy (ADR-044 point 9); a `llama-server`
        alias, an Ollama one and a vendor one are untouched by it."""
        if not self._serves_from_strata(alias):
            return None
        provider = self._provider_for_alias(alias)
        try:
            return await provider.peer_refusal(peer_id)
        except Exception as e:
            logger.error("Strata peer policy failed for '%s': %s", alias, e, exc_info=True)
            return f"'{alias}': this node cannot tell whether its engine is free ({type(e).__name__})"

    async def _send_engine_unavailable(
        self, peer_id: str, request_id: str, text: str, code: str = REFUSAL_PROVIDER_UNAVAILABLE,
    ) -> None:
        from dpc_protocol.protocol import create_remote_inference_response

        error_response = create_remote_inference_response(
            request_id=request_id, error=text, code=code,
        )
        try:
            await self.p2p_manager.send_message_to_peer(peer_id, error_response)
        except Exception as send_err:
            logger.error("Error sending inference error response to %s: %s", peer_id, send_err, exc_info=True)

    async def handle_transcription_request(self, peer_id: str, request_id: str, audio_base64: str, mime_type: str, model: str = None, provider: str = None, language: str = "auto", task: Optional[str] = None):
        """Handle incoming remote transcription request from a peer. `task` is None when the
        peer sent none: the provider's configured task then applies."""
        from dpc_protocol.protocol import create_remote_transcription_response
        import base64
        import tempfile
        import os

        logger.debug("Handling transcription request from %s (request_id: %s, mime_type: %s)", peer_id, request_id, mime_type)

        # Identity before every other gate (ADR-041 D2): a peer's claimed
        # node_id is proved only on direct TLS; an unproved transport must
        # neither query the firewall nor decode audio or run Whisper on the card.
        if await self._refuse_unproved_peer(
            peer_id, request_id, door="transcription", build_response=create_remote_transcription_response,
        ):
            return

        if not self.service.firewall.can_request_transcription(peer_id, model):
            logger.warning("Access denied: %s cannot request transcription%s", peer_id, f" for model {model}" if model else "")
            self._get_denial_collapser().record_and_log(
                logger,
                level=logging.WARNING,
                who=peer_id,
                surface="p2p",
                action="remote_transcription",
                target=model or provider or "default",
                correlation_id=request_id,
                outcome="denied",
                reason="firewall_denied",
            )
            error_response = create_remote_transcription_response(
                request_id=request_id,
                error=f"Access denied: You are not authorized to request transcription" + (f" for model {model}" if model else "")
            )
            try:
                await self.p2p_manager.send_message_to_peer(peer_id, error_response)
            except Exception as e:
                logger.error("Error sending transcription error response to %s: %s", peer_id, e, exc_info=True)
            return

        temp_audio_path = None
        started_at = datetime.now(timezone.utc)
        t0 = time.monotonic()
        try:
            logger.info("Running transcription for %s (model: %s, provider: %s, language: %s, task: %s)",
                       peer_id, model or 'default', provider or 'default', language, task)

            audio_data = base64.b64decode(audio_base64)
            ext_map = {
                "audio/webm": ".webm", "audio/opus": ".opus", "audio/ogg": ".ogg",
                "audio/wav": ".wav", "audio/mp3": ".mp3", "audio/mp4": ".mp4", "audio/mpeg": ".mp3"
            }
            file_ext = ext_map.get(mime_type, ".webm")

            with tempfile.NamedTemporaryFile(delete=False, suffix=file_ext) as temp_file:
                temp_audio_path = temp_file.name
                temp_file.write(audio_data)

            provider_alias_to_use = provider
            if model and not provider:
                found_alias = self.service.llm_manager.find_provider_by_model(model)
                if found_alias:
                    provider_alias_to_use = found_alias
                else:
                    raise ValueError(f"No provider found for model '{model}'")

            provider_instance = self.service.llm_manager.providers.get(provider_alias_to_use)
            if not hasattr(provider_instance, 'transcribe'):
                raise ValueError(f"Provider '{provider_alias_to_use}' does not support transcription")

            overrides = {}
            if language != "auto":
                overrides["language"] = language
            if task:
                overrides["task"] = task

            # ADR-052 L13: no bound of its own; the lease line gives a peer what is left of the
            # guest's 120 s once its own work (`expected_s`) is counted.
            from .managers.llama_server_supervisor import serving_a_peer
            from .providers.whisper_provider import card_ask, transcribe_with_route

            async def the_peer_is_still_there() -> None:
                # L13 point 3, the one cheap guard: in the wait and at the grant.
                if peer_id not in self.p2p_manager.peers:
                    raise _PeerLeft(peer_id)

            with serving_a_peer(peer_id):
                # The probe runs under the peer mark too (Zcode #22-4): `to_thread` carries the
                # context, so the time spent reading the length is the peer's, as the call is.
                ask = await asyncio.to_thread(card_ask, provider_instance, f"peer {peer_id}", temp_audio_path)
                ask["check"] = the_peer_is_still_there
                result = await transcribe_with_route(provider_instance, temp_audio_path, **overrides, **ask)
            logger.info("Transcription completed successfully for %s", peer_id)
            serving_alias = provider_alias_to_use or "whisper"
            served_model = model or getattr(provider_instance, "model", None) or provider_alias_to_use
            try:
                self._record_peer_call(
                    peer_id=peer_id,
                    request_id=request_id,
                    serving_alias=serving_alias,
                    result={
                        "response": result.get("text", ""),
                        "prompt_tokens": 0,
                        "response_tokens": 0,
                        "thinking_tokens": 0,
                        "counts_source": "ours",
                    },
                    model=served_model,
                    started_at=started_at,
                    duration_s=max(0.0, time.monotonic() - t0),
                )
            except Exception as ledger_err:
                logger.warning("NodeLedger write failed for peer transcription %s: %s", peer_id, ledger_err)
            describe_rule = getattr(self.service.firewall, "describe_transcription_allow_rule", None)
            allow_rule = describe_rule(peer_id, model) if callable(describe_rule) else None
            record_and_log(
                logger,
                who=peer_id,
                surface="p2p",
                action="remote_transcription",
                target=serving_alias,
                correlation_id=request_id,
                outcome="ok",
                meta={
                    "rule": allow_rule,
                    "model": served_model,
                    "audio_duration_s": result.get("duration"),
                },
            )

            success_response = create_remote_transcription_response(
                request_id=request_id,
                text=result.get("text", ""),
                language=result.get("language"),
                duration_seconds=result.get("duration"),
                provider=result.get("provider") or provider_alias_to_use
            )
            await self.p2p_manager.send_message_to_peer(peer_id, success_response)

        except _PeerLeft:
            self.transcription_answers_dropped += 1
            logger.info("Transcription answer dropped, request gone: %s left before the card was its "
                        "(%d dropped so far)", peer_id, self.transcription_answers_dropped)
        except Exception as e:
            if _taken_out_by_owner_cause(e):
                logger.info("Peer transcription for %s taken out of GPU card queue by owner", peer_id)
                error_response = create_remote_transcription_response(
                    request_id=request_id,
                    error="This node's owner took the request out of the GPU card queue; try again later.",
                )
            else:
                logger.error("Transcription failed for %s: %s", peer_id, e, exc_info=True)
                error_response = create_remote_transcription_response(request_id=request_id, error=str(e))
            try:
                await self.p2p_manager.send_message_to_peer(peer_id, error_response)
            except Exception as send_err:
                logger.error("Error sending transcription error response to %s: %s", peer_id, send_err, exc_info=True)
        finally:
            if temp_audio_path and os.path.exists(temp_audio_path):
                try:
                    os.unlink(temp_audio_path)
                except Exception as cleanup_err:
                    logger.warning("Failed to delete temporary audio file %s: %s", temp_audio_path, cleanup_err)

    async def handle_get_providers_request(self, peer_id: str):
        """Handle GET_PROVIDERS request — send available providers filtered by firewall."""
        from dpc_protocol.protocol import create_providers_response

        logger.debug("Handling GET_PROVIDERS request from %s", peer_id)

        # The selection lives in `CoreService.menu_for_peer`, which the
        # save-triggered notify path calls too: one builder, so a peer is told
        # the same thing whether it asked or was notified.
        filtered_providers, reason = self.service.menu_for_peer(peer_id)

        logger.debug("Sending %d providers to %s", len(filtered_providers), peer_id)
        if not filtered_providers and reason:
            logger.info("Answering %s with an empty menu: %s", peer_id, reason)

        response = create_providers_response(filtered_providers)
        try:
            await self.p2p_manager.send_message_to_peer(peer_id, response)
        except Exception as e:
            logger.error("Error sending providers response to %s: %s", peer_id, e, exc_info=True)

    async def handle_providers_response(self, peer_id: str, providers: list):
        """Handle PROVIDERS_RESPONSE — store in metadata and resolve pending requests."""
        logger.debug("Received %d providers from %s", len(providers), peer_id)

        if peer_id not in self.service.peer_metadata:
            self.service.peer_metadata[peer_id] = {}
        self.service.peer_metadata[peer_id]["providers"] = providers

        pending_future = self.service._pending_providers_requests.pop(peer_id, None)
        if pending_future and not pending_future.done():
            pending_future.set_result(providers)
            logger.debug("Resolved pending providers request for %s", peer_id)

        await self.service.local_api.broadcast_event("peer_providers_updated", {
            "node_id": peer_id,
            "providers": providers
        })

    # ─────────────────────────────────────────────────────────────
    # Music capabilities (ADR-054 S1): which music steps a peer shares
    # ─────────────────────────────────────────────────────────────

    async def handle_music_capabilities_request(self, peer_id: str, request_id: Any) -> None:
        """Answer MUSIC_CAPABILITIES_REQUEST: proof first, then the firewall `music`
        section, then the per-step report from a whitelist (ADR-054 D2, D3)."""
        from dpc_protocol.protocol import REFUSAL_NOT_ALLOWED, create_music_capabilities_response
        from .music.provenance import PrivacyError, check_privacy, compact_json

        request_id = request_id if isinstance(request_id, str) else ""
        # Identity before every other gate (ADR-041 D2), as the inference door.
        if await self._refuse_unproved_peer(
            peer_id, request_id, door="music", build_response=create_music_capabilities_response,
        ):
            return

        firewall = self.service.firewall
        if not firewall.can_request_music(peer_id):
            # One text for off, unlisted and blocked: no oracle of what is set up here.
            self._get_denial_collapser().record_and_log(
                logger, level=logging.WARNING, who=peer_id, surface="p2p", action="music_capabilities",
                target="music", correlation_id=request_id, outcome="denied", reason="firewall_denied",
            )
            response = create_music_capabilities_response(
                request_id=request_id, error=MUSIC_NOT_ALLOWED_TEXT, code=REFUSAL_NOT_ALLOWED,
            )
        else:
            try:
                store = await self.service._music_jobs()
                judge = bool(self.service._music_qc_judge_alias())
                report = await asyncio.to_thread(
                    store.capabilities.peer_report, list(firewall.music_steps), list(firewall.music_adapters),
                    judge_configured=judge,
                )
                check_privacy(compact_json(report))
                response = create_music_capabilities_response(
                    request_id=request_id, steps=report["steps"], adapters=report["adapters"],
                )
                record_and_log(
                    logger, who=peer_id, surface="p2p", action="music_capabilities", target="music",
                    correlation_id=request_id, outcome="ok",
                    meta={"shared": sorted(s for s, e in report["steps"].items() if e["status"] != "not_shared")},
                )
            except PrivacyError as exc:
                logger.error("Music capability report for %s not sent: %s", peer_id, exc)
                response = create_music_capabilities_response(
                    request_id=request_id, error="The music report could not be built on this node.",
                )
            except Exception as exc:
                logger.error("Music capability report for %s failed: %s", peer_id, exc, exc_info=True)
                response = create_music_capabilities_response(
                    request_id=request_id, error="The music report could not be built on this node.",
                )
        try:
            await self.p2p_manager.send_message_to_peer(peer_id, response)
        except Exception as e:
            logger.error("Error sending music capabilities response to %s: %s", peer_id, e, exc_info=True)

    async def handle_music_capabilities_response(self, peer_id: str, payload: Dict[str, Any]) -> None:
        """A peer's answer: keep its normalized report (whitelisted again here) or drop the
        old one on a refusal, and wake the request that asked."""
        from .music.capabilities import normalize_peer_report

        payload = payload if isinstance(payload, dict) else {}
        future = self._pending_music_capabilities.pop((peer_id, payload.get("request_id")), None)
        if future is None:
            logger.debug("Music capabilities response from %s answers no request of ours; ignored", peer_id)
            return
        meta = self.service.peer_metadata.setdefault(peer_id, {})
        if payload.get("status") == "success":
            report = normalize_peer_report(payload)
            meta["music_capabilities"] = report
            result: Dict[str, Any] = {"status": "success", **report}
        else:
            meta.pop("music_capabilities", None)
            code = payload.get("code") if isinstance(payload.get("code"), str) else ""
            error = payload.get("error") if isinstance(payload.get("error"), str) else "refused"
            result = {"status": "error", "error": error[:300], "code": code}
        if not future.done():
            future.set_result(result)

    async def request_music_capabilities_from_peer(self, peer_id: str, timeout: float = 10.0) -> Dict[str, Any]:
        """Ask one connected peer for its music report; `{status, ...}` as
        `handle_music_capabilities_response` resolves it, or a timeout error."""
        import uuid
        from dpc_protocol.protocol import create_music_capabilities_request

        if peer_id not in self.p2p_manager.peers:
            return {"status": "error", "error": f"Peer {peer_id} is not connected", "code": ""}
        request_id = str(uuid.uuid4())
        key = (peer_id, request_id)
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending_music_capabilities[key] = future
        try:
            await self.p2p_manager.send_message_to_peer(peer_id, create_music_capabilities_request(request_id))
            return await asyncio.wait_for(future, timeout=timeout)
        except asyncio.TimeoutError:
            return {"status": "error", "error": f"No music report from {peer_id} within {timeout:g} s", "code": ""}
        finally:
            self._pending_music_capabilities.pop(key, None)

    def peer_music_reports(self) -> Dict[str, Dict[str, Any]]:
        """The kept music reports of the peers connected now, with each peer's name."""
        out: Dict[str, Dict[str, Any]] = {}
        for peer_id in list(getattr(self.p2p_manager, "peers", {}) or {}):
            meta = self.service.peer_metadata.get(peer_id) or {}
            report = meta.get("music_capabilities")
            if isinstance(report, dict):
                out[peer_id] = {**report, "name": meta.get("name")}
        return out

    # ─────────────────────────────────────────────────────────────
    # One music call (ADR-054 S2): the owner's door and the peer's request
    # ─────────────────────────────────────────────────────────────

    def _music_folder(self) -> Any:
        """The door's one folder of calls (D5), made on first use."""
        if self._music_call_folder is None:
            from .music.peer_calls import PeerCallFolder
            self._music_call_folder = PeerCallFolder(self.service.settings.dpc_home_dir)
        return self._music_call_folder

    def _music_hold_s(self) -> float:
        """`[music] peer_result_hold_h` in seconds (default 24 h; a bad value falls back with a warning)."""
        from .music.peer_calls import HOLD_H_DEFAULT, hold_hours_of

        get = getattr(getattr(self.service, "settings", None), "get", None)
        raw: Any = None
        if callable(get):
            try:
                raw = get("music", "peer_result_hold_h", str(HOLD_H_DEFAULT))
            except Exception:
                logger.warning("Reading [music] peer_result_hold_h failed; using %s", HOLD_H_DEFAULT, exc_info=True)
        if isinstance(raw, bool) or not isinstance(raw, (str, int, float)):
            return HOLD_H_DEFAULT * 3600.0          # no settings to read (a stand-in service)
        return hold_hours_of(raw) * 3600.0

    def sweep_music_calls(self) -> int:
        """At a start (ADR-054 D5, D7): a call an earlier run left running becomes failed
        `owner_restarted` and is held, never run again; what is past its hold or belongs to no call
        goes. Never raises; how many entries went."""
        try:
            gone, restarted = self._music_folder().sweep(self._music_hold_s())
        except Exception:
            logger.warning("Sweeping the music call folder failed", exc_info=True)
            return 0
        if gone:
            logger.info("Removed %d music call file(s) left by an earlier run", gone)
        if restarted:
            logger.info("%d music call(s) cut by the restart are held as owner_restarted", restarted)
        return gone

    def _music_card_problem(self, engines: Any, engine: Any) -> Optional[str]:
        """Why a peer's call may not have the card now (ADR-054 Amendment 2), or None: an owner's
        music job queued or running, the engine or the other music engine busy, or the lease's own
        rule (an owner waiting in either line, a busy holder, or one a peer may not swap out)."""
        from .managers.card_lease import why_a_peer_may_not_have_the_card

        runner = getattr(self.service, "_music_runner_instance", None)
        pending = getattr(runner, "has_pending_card_jobs", None)
        if callable(pending) and pending():
            return "an owner's music job is queued or running"
        if getattr(engine, "busy", False) or getattr(engine, "state", None) == "starting":
            return "the engine is busy"
        if engines.busy_other(getattr(engine, "KEY", "yue2")) is not None:
            return "the other music engine is busy"
        return why_a_peer_may_not_have_the_card(engine.card_lease)

    async def _send_music_status(self, peer_id: str, request_id: str, status: str, error: Optional[str] = None,
                                 code: Optional[str] = None, failure_class: Optional[str] = None) -> None:
        from dpc_protocol.protocol import create_music_call_status
        try:
            await self.p2p_manager.send_message_to_peer(peer_id, create_music_call_status(
                request_id, status, error=error, code=code, failure_class=failure_class))
        except Exception as e:
            logger.error("Error sending music call status to %s: %s", peer_id, e)

    async def handle_music_call_request(self, peer_id: str, payload: Dict[str, Any]) -> None:
        """MUSIC_CALL_REQUEST: proof first, then the firewall `music` section for this step and its
        adapters, then a request id the door already has (answered from its call), a free card
        (Amendment 2: refused at once, never queued), one call per peer, the typed rebuild (D3),
        and the call itself (`_serve_music_call`)."""
        from dpc_protocol.protocol import (MUSIC_CALL_BUSY, MUSIC_CALL_FAILED, MUSIC_CALL_NOT_ALLOWED,
                                           REFUSAL_NOT_ALLOWED, create_music_call_status)
        from .music.peer_calls import CallRefused, ENGINE_FAILED, INVALID_PARAMS, rebuild_call

        payload = payload if isinstance(payload, dict) else {}
        request_id = payload.get("request_id")
        request_id = request_id if isinstance(request_id, str) and 0 < len(request_id) <= 128 else ""
        if await self._refuse_unproved_peer(peer_id, request_id, door="music", build_response=create_music_call_status):
            return
        kind = payload.get("kind") if isinstance(payload.get("kind"), str) else ""
        raw = payload.get("params")
        adapters = raw.get("adapters") if isinstance(raw, dict) else None
        names = [a.get("name") if isinstance(a, dict) else a for a in adapters] if isinstance(adapters, list) else []
        names = [n if isinstance(n, str) else repr(n) for n in names]
        if not self.service.firewall.can_request_music(peer_id, kind, names):
            # One text for off, unlisted, blocked, an unshared step and an unshared adapter.
            self._get_denial_collapser().record_and_log(
                logger, level=logging.WARNING, who=peer_id, surface="p2p", action="music_call",
                target="music", correlation_id=request_id, outcome="denied", reason="firewall_denied",
            )
            await self._send_music_status(peer_id, request_id, MUSIC_CALL_NOT_ALLOWED,
                                          error=MUSIC_NOT_ALLOWED_TEXT, code=REFUSAL_NOT_ALLOWED)
            return
        if not request_id:
            await self._send_music_status(peer_id, request_id, MUSIC_CALL_FAILED, error="a call needs a request_id",
                                          failure_class=INVALID_PARAMS)
            return
        # A request id this door already has is answered from its call, never run again (D7).
        if await self._answer_a_known_music_call(peer_id, request_id):
            return
        try:
            from .music import audiocpp as ac
            from .music import job_schemas as js
            from .music.runner import yue2_on_audiocpp
            store = await self.service._music_jobs()
            engines = self.service._music_engine_set()
            ac_engine = engines.find(ac.KEY)
            if ac_engine is not None and isinstance(raw, dict) and await asyncio.to_thread(
                yue2_on_audiocpp, js.GENERATE_FROM_TEXT, raw, ac_engine
            ):
                engine = ac_engine
            else:
                engine = engines.find("yue2")
        except Exception:
            logger.error("The music service did not open for a peer's call", exc_info=True)
            engines = engine = store = None
        if engine is None:
            await self._send_music_status(peer_id, request_id, MUSIC_CALL_FAILED,
                                          error="no YuE2 engine is set up on this node", failure_class=ENGINE_FAILED)
            return
        problem = self._music_card_problem(engines, engine)
        if problem is not None:
            logger.info("Music call %s of %s refused: the card is not free (%s)", request_id, peer_id, problem)
            await self._send_music_status(peer_id, request_id, MUSIC_CALL_BUSY, error=MUSIC_BUSY_TEXT)
            return
        # The card check above only reads; the card is taken later, after awaits. One call on this
        # node at a time, whoever's: the check and the mark below share one synchronous stretch, so
        # two peers asking together cannot both pass (Zcode #82 A).
        if peer_id in self._music_calls_in:
            await self._send_music_status(peer_id, request_id, MUSIC_CALL_BUSY, error=MUSIC_ONE_CALL_TEXT)
            return
        if self._music_calls_in:
            logger.info("Music call %s of %s refused: another peer's call holds the card", request_id, peer_id)
            await self._send_music_status(peer_id, request_id, MUSIC_CALL_BUSY, error=MUSIC_BUSY_TEXT)
            return
        self._music_calls_in[peer_id] = request_id
        self._music_call_cancels[(peer_id, request_id)] = asyncio.Event()
        try:
            try:
                params, body, vseed = await asyncio.to_thread(
                    rebuild_call, store.capabilities, engine, kind, raw, payload.get("seed"), payload.get("variant"))
            except CallRefused as exc:
                await self._send_music_status(peer_id, request_id, MUSIC_CALL_FAILED, error=exc.message,
                                              failure_class=exc.failure_class)
                return
            except Exception as exc:
                # Anything else must still answer the peer, or it waits out its own bound (Zcode #91).
                logger.error("Music call %s of %s could not be rebuilt: %s", request_id, peer_id, exc, exc_info=True)
                await self._send_music_status(peer_id, request_id, MUSIC_CALL_FAILED,
                                              error="the call failed on this node", failure_class=ENGINE_FAILED)
                return
            await self._serve_music_call(peer_id, request_id, kind, engines, engine, params, body)
        finally:
            self._end_music_call_mark(peer_id, request_id)

    def _end_music_call_mark(self, peer_id: str, request_id: str) -> None:
        """Let the next call in: the peer's ACK ends a call, before its folder is deleted, so the
        peer's next variant is not refused as its own unfinished call (Zcode #91)."""
        if self._music_calls_in.get(peer_id) == request_id:
            del self._music_calls_in[peer_id]
        self._music_call_cancels.pop((peer_id, request_id), None)

    def _music_ask_again(self, key: tuple) -> bool:
        """A repeat of a call whose output is being delivered: that delivery starts again from the
        first chunk (the peer reset its side when it asked). False when none is under way."""
        again = self._music_delivering.get(key)
        if again is None:
            return False
        again.set()
        ack = self._music_acks.get(key)
        if ack is not None and not ack.done():
            ack.set_result(_MUSIC_SEND_AGAIN)
        return True

    async def _answer_a_known_music_call(self, peer_id: str, request_id: str) -> bool:
        """A request whose call this door has (ADR-054 D7, never run twice): still running here is
        answered `running`; done is delivered again; failed fails again with its class. A call found
        `running` that this process does not serve was cut by a restart: `owner_restarted`. False
        for a call the door does not have (no record, or one past its hold)."""
        from dpc_protocol.protocol import MUSIC_CALL_FAILED, MUSIC_CALL_RUNNING
        from .music.peer_calls import CALL_DONE, CALL_FAILED, OWNER_RESTARTED, RESTARTED_TEXT

        key = (peer_id, request_id)
        if self._music_ask_again(key):
            return True
        folder = self._music_folder()
        found = await asyncio.to_thread(folder.lookup, peer_id, request_id)
        if self._music_ask_again(key):          # the call reached its delivery during the read
            return True
        live = key in self._music_calls_served
        if found is None:
            if live:
                await self._send_music_status(peer_id, request_id, MUSIC_CALL_RUNNING)
            return live
        path, record = found
        state = record.get("state")
        if state == CALL_DONE:
            logger.info("Music call %s of %s asked again: its held output is sent again", request_id, peer_id)
            await self._send_held_music_call(peer_id, request_id, path, record)
        elif state == CALL_FAILED:
            await self._send_music_status(peer_id, request_id, MUSIC_CALL_FAILED,
                                          error=str(record.get("error") or "the call failed on this node"),
                                          failure_class=str(record.get("class") or "") or None)
        elif live:
            await self._send_music_status(peer_id, request_id, MUSIC_CALL_RUNNING)
        else:
            await asyncio.to_thread(folder.hold, path, record, self._music_hold_s(), state=CALL_FAILED,
                                    error=RESTARTED_TEXT, **{"class": OWNER_RESTARTED})
            await self._send_music_status(peer_id, request_id, MUSIC_CALL_FAILED, error=RESTARTED_TEXT,
                                          failure_class=OWNER_RESTARTED)
        return True

    async def _deliver_music_output(self, peer_id: str, request_id: str, passport: Dict[str, Any],
                                    media: Dict[str, Any], wav: Any) -> Optional[str]:
        """MUSIC_CALL_RESULT, the chunks, then the wait for the ACK; all of it again from the start
        when the peer asks for the call again meanwhile. The ACK's status, `cancelled`, or None when
        no ACK came. Raises ConnectionError when a send fails and the peer has not asked again."""
        from dpc_protocol.protocol import MUSIC_ACK_RECEIVED, create_music_call_result
        from .music.peer_calls import ACK_WAIT_S

        key = (peer_id, request_id)
        again = self._music_delivering.setdefault(key, asyncio.Event())
        while True:
            again.clear()
            ack: asyncio.Future = asyncio.get_running_loop().create_future()
            self._music_acks[key] = ack
            try:
                cancelled = self._music_call_cancels.get(key)
                if cancelled is not None and cancelled.is_set():
                    # The peer gave the call up between the run's last check and this wait: nothing is sent.
                    return "cancelled"
                await self.p2p_manager.send_message_to_peer(
                    peer_id, create_music_call_result(request_id, passport, media))
                await self._send_music_media(peer_id, request_id, media["media_id"], wav, media["chunks"])
                try:
                    answer = await asyncio.wait_for(ack, timeout=ACK_WAIT_S)
                except asyncio.TimeoutError:
                    answer = None
            except ConnectionError:
                if not again.is_set():
                    raise
                continue
            finally:
                if self._music_acks.get(key) is ack:
                    del self._music_acks[key]
            if answer in (MUSIC_ACK_RECEIVED, "cancelled"):
                return answer
            if answer == _MUSIC_SEND_AGAIN or again.is_set():
                continue
            return answer

    async def _send_held_music_call(self, peer_id: str, request_id: str, path: Any, record: Dict[str, Any]) -> None:
        """Send a held output again (D7 re-fetch): no engine, no card, no second usage row. Taken:
        the folder goes; not taken: held again from now."""
        from dpc_protocol.protocol import MUSIC_ACK_RECEIVED, MUSIC_CALL_FAILED
        from .music.peer_calls import ENGINE_FAILED

        key = (peer_id, request_id)
        folder = self._music_folder()
        wav = path / str(record.get("output") or "")
        media, passport = record.get("media"), record.get("passport")
        if not (isinstance(media, dict) and isinstance(passport, dict) and wav.is_file()):
            logger.warning("Music call %s of %s: its held output is unreadable; it is removed", request_id, peer_id)
            await asyncio.to_thread(folder.remove, path)
            await self._send_music_status(peer_id, request_id, MUSIC_CALL_FAILED,
                                          error="the output held on this node is gone", failure_class=ENGINE_FAILED)
            return
        self._music_delivering[key] = asyncio.Event()
        answer = None
        try:
            answer = await self._deliver_music_output(peer_id, request_id, passport, media, wav)
        except ConnectionError as exc:
            logger.info("Music call %s of %s: the held output could not be sent again (%s)", request_id, peer_id, exc)
        except Exception as exc:
            logger.warning("Music call %s of %s: sending the held output again failed: %s", request_id, peer_id,
                           exc, exc_info=True)
        finally:
            self._music_delivering.pop(key, None)
        if answer in (MUSIC_ACK_RECEIVED, "cancelled"):
            logger.info("Music call %s of %s: %s; its output is deleted here", request_id, peer_id,
                        "delivered" if answer == MUSIC_ACK_RECEIVED else "cancelled by the peer")
            await asyncio.to_thread(folder.remove, path)
        else:
            await asyncio.to_thread(folder.hold, path, record, self._music_hold_s())

    async def _serve_music_call(self, peer_id: str, request_id: str, kind: str, engines: Any, engine: Any,
                                params: Dict[str, Any], body: bytes) -> None:
        """Run one admitted call and hand its output over: the engine under its lease use with the
        peer mark (L13: the lease grants a peer whose trip fits; a call is one variant), then the
        passport, the served row (D6), MUSIC_CALL_RESULT and the media chunks, all still under the
        mark. The call's record follows it (D7): the folder goes when the peer takes the output or
        cancels, or when the call never ran (dropped, busy); an output not taken and a failure are
        held for `peer_result_hold_h`."""
        import json as _json
        import uuid
        from dpc_protocol.protocol import (MUSIC_ACK_RECEIVED, MUSIC_CALL_BUSY, MUSIC_CALL_FAILED,
                                           MUSIC_CALL_RUNNING)
        from .managers.card_lease import LeaseRefusal
        from .managers.llama_server_supervisor import serving_a_peer
        from .music import provenance as prov
        from .music.engine_base import MusicEngineError
        from .music.peer_calls import (ACK_WAIT_S, CALL_DONE, CALL_FAILED, CANCELLED_BY_OWNER, ENGINE_FAILED,
                                       MEDIA_CHUNK_BYTES, MEDIA_FORMAT, MEDIA_MAX_BYTES, OUTPUT_NAME,
                                       OWNER_RESTARTED, PRIVACY_CHECK, START_REFUSALS_THAT_ARE_BUSY, TIMED_OUT,
                                       CallCancelledByOwner, engine_output_of, expected_s_of, run_yue2_synth)
        from .process_registry import get_registry

        store = self._music_folder()
        folder = None
        record: Optional[Dict[str, Any]] = None     # once the output is done
        failure: Optional[tuple] = None             # (class, words) of a failed status sent
        delivered = False                           # taken, or cancelled by the peer: nothing to hold
        cut = False
        key = (peer_id, request_id)
        wait_s = float(getattr(self.service.firewall, "music_peer_wait_s", 1800) or 1800)

        cancelled = self._music_call_cancels.get(key)

        async def the_peer_has_not_cancelled() -> None:
            if cancelled is not None and cancelled.is_set():
                raise _PeerCancelled(peer_id)

        async def the_peer_is_still_there() -> None:
            # Only while the call waits for the card: once the engine runs, a peer that leaves gets
            # its output held (D7), so the run itself checks only the cancel.
            if peer_id not in self.p2p_manager.peers:
                raise _PeerLeft(peer_id)
            await the_peer_has_not_cancelled()

        async def fail(words: str, failure_class: str) -> None:
            nonlocal failure
            failure = (failure_class, words)
            await self._send_music_status(peer_id, request_id, MUSIC_CALL_FAILED, error=words,
                                          failure_class=failure_class)

        from .music import audiocpp as ac
        from .music import job_schemas as js
        is_audiocpp = getattr(engine, "KEY", None) == ac.KEY
        engine_name = ac.ENGINE_ID if is_audiocpp else "yue2.cpp"
        backbone = params.get("backbone") or js.YUE2_BACKBONE_DEFAULT
        vram_mib: Optional[int] = None
        if is_audiocpp:
            prec = await asyncio.to_thread(engine.yue2_precision, backbone)
            vram_mib = getattr(prec, "vram_mib", None)
        self._music_calls_served.add(key)
        try:
            folder = await asyncio.to_thread(store.open_call, peer_id, request_id, kind)
            with serving_a_peer(peer_id):
                started_at = datetime.now(timezone.utc)
                t0 = time.monotonic()
                try:
                    lease_kw = {"vram_mib": vram_mib} if (is_audiocpp and vram_mib is not None) else {}
                    async with engine.in_use(f"music call of peer {peer_id}", check=the_peer_is_still_there,
                                             expected_s=expected_s_of(params), **lease_kw):
                        # Only now is the call running: a lease refusal above answers busy (Zcode #82).
                        await self._send_music_status(peer_id, request_id, MUSIC_CALL_RUNNING)
                        out = await run_yue2_synth(engines, engine, params, body, folder, timeout_s=wait_s,
                                                   check=the_peer_has_not_cancelled)
                finally:
                    card_s = max(0.0, time.monotonic() - t0)
                    engine.card_lease.release_when_empty("a peer's music call ended with no engine running",
                                                         holds=engine.alive)
                wav = out["wav"]
                if is_audiocpp:
                    engine_output = await asyncio.to_thread(engine_output_of, wav, out["latent_sha256"], fmt="wav")
                else:
                    engine_output = await asyncio.to_thread(engine_output_of, wav, out["latent_sha256"])
                size = wav.stat().st_size
                if size <= 0 or size > MEDIA_MAX_BYTES:
                    raise MusicEngineError("engine_failed", f"the engine's output is {size} bytes")
                sent = _json.loads(body.decode("utf-8"))
                device = await asyncio.to_thread(prov.device_identity)
                out_engine = out.get("engine") or engine_name
                if out_engine == ac.ENGINE_ID:
                    passport_replay = {"sent": sent, "replay": out["replay"], "backbone": backbone,
                                       "precision": out.get("precision")}
                else:
                    passport_replay = {"sent": sent, "replay": out["replay"], "lm_seed": sent.get("lm_seed"),
                                       "backbone": backbone}
                passport, _text = prov.build_passport(
                    engine=out_engine, identity=out["identity"], engine_output=engine_output, device=device,
                    replay=passport_replay)
                self._record_music_call(peer_id=peer_id, request_id=request_id, kind=kind, passport=passport,
                                        started_at=started_at, duration_s=card_s)
                chunks = max(1, -(-size // MEDIA_CHUNK_BYTES))
                media = {"media_id": uuid.uuid4().hex, "format": MEDIA_FORMAT, "bytes": size,
                         "sha256": engine_output["sha256"], "chunk_bytes": MEDIA_CHUNK_BYTES, "chunks": chunks}
                # Done and held from here, before the first send: a repeat from now on, or a restart,
                # finds the output to send again (the delivery is registered first, so a repeat in
                # between restarts it rather than starting a second one).
                self._music_delivering[key] = asyncio.Event()
                record = await asyncio.to_thread(
                    store.hold, folder, {"request_id": request_id, "peer_id": peer_id, "kind": kind},
                    self._music_hold_s(), state=CALL_DONE, passport=passport, media=media, output=OUTPUT_NAME)
                answer = await self._deliver_music_output(peer_id, request_id, passport, media, wav)
            delivered = answer in (MUSIC_ACK_RECEIVED, "cancelled")
            outcome = ("delivered" if answer == MUSIC_ACK_RECEIVED else "cancelled by the peer" if delivered else
                       "rejected by the peer" if answer else f"not acknowledged within {ACK_WAIT_S:g} s")
            log = logger.info if delivered else logger.warning
            log("Music call %s of %s: %s; its output is %s here", request_id, peer_id, outcome,
                "deleted" if delivered else "held")
            record_and_log(logger, who=peer_id, surface="p2p", action="music_call", target=kind,
                           correlation_id=request_id, outcome="ok" if answer == MUSIC_ACK_RECEIVED else "error",
                           meta={"delivered": answer == MUSIC_ACK_RECEIVED, "card_s": round(card_s, 1)})
        except _PeerLeft:
            logger.info("Music call %s dropped: %s left before it ended", request_id, peer_id)
        except _PeerCancelled:
            delivered = True
            logger.info("Music call %s of %s cancelled by the peer; its engine work is stopped", request_id,
                        peer_id)
        except ConnectionError as exc:
            if record is not None:
                # The peer is gone mid-send: the output is held; the peer asks again on reconnect (D7).
                logger.warning("Music call %s of %s: the output could not be sent (%s); it is held", request_id,
                               peer_id, exc)
            else:
                logger.warning("Music call %s of %s failed: %s", request_id, peer_id, exc)
                await fail("the call failed on this node", ENGINE_FAILED)
        except LeaseRefusal as exc:
            logger.info("Music call %s of %s refused by the card lease: %s", request_id, peer_id, exc)
            await self._send_music_status(peer_id, request_id, MUSIC_CALL_BUSY, error=MUSIC_BUSY_TEXT)
        except asyncio.TimeoutError:
            logger.warning("Music call %s of %s ran past its %g s", request_id, peer_id, wait_s)
            await fail(f"the call did not finish within {wait_s:g} s", TIMED_OUT)
        except CallCancelledByOwner as exc:
            # The owner's Stop, or a restart for the owner's own job: the engine is fine and a retry may
            # pass, so the peer is not told it failed (Zcode #82 B; D7). A stop because this backend is
            # shutting down is the owner restarting (D7 `owner_restarted`; Zcode #91).
            logger.info("Music call %s of %s cancelled on this node: %s", request_id, peer_id, exc)
            if get_registry().stopping:
                await fail("the owner's node is restarting, try again later", OWNER_RESTARTED)
            else:
                await fail("the owner of this node took the engine, try again later", CANCELLED_BY_OWNER)
        except prov.PrivacyError as exc:
            logger.error("Music call %s of %s: the passport failed the privacy check (%s)", request_id, peer_id, exc)
            await fail("the output's passport could not be sent", PRIVACY_CHECK)
        except MusicEngineError as exc:
            # The engine's own words may hold a path, and its log tail the peer's text: the first line is
            # logged here (the engine's log keeps the rest, D5), nothing of it is sent.
            logger.warning("Music call %s of %s failed in %s (%s): %s", request_id, peer_id, engine_name, exc.code,
                           str(exc.message).splitlines()[0][:200] if exc.message else "")
            if exc.code in START_REFUSALS_THAT_ARE_BUSY:
                # Not enough free memory or the card taken at the start: busy now, the peer tries again (Zcode #91).
                await self._send_music_status(peer_id, request_id, MUSIC_CALL_BUSY, error=MUSIC_BUSY_TEXT)
            elif exc.code == "backend_stopping":
                await fail("the owner's node is restarting, try again later", OWNER_RESTARTED)
            else:
                await fail(f"{engine_name} failed on this node", ENGINE_FAILED)
        except Exception as exc:
            logger.error("Music call %s of %s failed: %s", request_id, peer_id, exc, exc_info=True)
            await fail("the call failed on this node", ENGINE_FAILED)
        except asyncio.CancelledError:
            # Cut, as at a shutdown: a `running` record stays and reads as owner_restarted (D7).
            cut = True
            raise
        finally:
            self._music_acks.pop(key, None)
            self._music_delivering.pop(key, None)
            try:
                if folder is None or cut:
                    pass
                elif failure is not None:
                    await asyncio.to_thread(store.hold, folder, {"request_id": request_id, "peer_id": peer_id,
                                                                 "kind": kind}, self._music_hold_s(),
                                            state=CALL_FAILED, error=failure[1], **{"class": failure[0]})
                elif record is not None and not delivered:
                    await asyncio.to_thread(store.hold, folder, record, self._music_hold_s())
                else:
                    await asyncio.to_thread(store.remove, folder)
                if folder is not None and not cut and cancelled is not None and cancelled.is_set():
                    # The peer gave the call up, before or while it was put away: it never asks for it
                    # again, so nothing is held for it (D5).
                    await asyncio.to_thread(store.remove, folder)
            finally:
                self._music_calls_served.discard(key)
                self._end_music_call_mark(peer_id, request_id)

    async def _send_music_media(self, peer_id: str, request_id: str, media_id: str, path: Any, chunks: int) -> None:
        """The output in MUSIC_MEDIA_CHUNK frames, on the data lane behind chat where the connection has one
        (send_lanes.py); never a chat history line (D3)."""
        import base64
        from dpc_protocol.protocol import create_music_media_chunk
        from .music.peer_calls import MEDIA_CHUNK_BYTES

        on_data_lane = getattr(type(self.p2p_manager), "send_data_window", None) is not None
        with open(path, "rb") as fh:
            for index in range(chunks):
                data = fh.read(MEDIA_CHUNK_BYTES)
                frame = create_music_media_chunk(request_id, media_id, index, base64.b64encode(data).decode("ascii"))
                if on_data_lane:
                    result = await self.p2p_manager.send_data_window(peer_id, [frame], still_sending=lambda: True,
                                                                     drain_timeout_s=60.0)
                    if result.frames != 1:
                        raise ConnectionError(f"chunk {index} of a music call did not leave for {peer_id}")
                else:
                    await self.p2p_manager.send_message_to_peer(peer_id, frame)

    def _record_music_call(self, *, peer_id: str, request_id: str, kind: str, passport: Dict[str, Any],
                           started_at: datetime, duration_s: float) -> None:
        """One served row per call (ADR-054 D6): the peer's, on this node's card, no tokens, no
        tariff (Q4); the card costs this node nothing in no currency, as a local engine's call."""
        from .p2p_manager import peer_proof

        proved, connection_type = peer_proof(getattr(self.p2p_manager, "peers", None), peer_id)
        try:
            row = usage_row(
                request_id=request_id, caller=peer_id, caller_kind=PEER_CALLER_KIND,
                alias=MUSIC_CALL_ALIAS_PREFIX + kind, model=_music_model_of(passport), route="local",
                prompt_tokens=None, completion_tokens=None, thinking_tokens=None, counts_source="ours",
                started_at=started_at, duration_s=duration_s, billing="subscription", cost_amount=0.0,
                peer_proved=proved, peer_connection_type=connection_type,
            )
        except Exception:
            logger.error("Usage row for music call %s of %s was not built", request_id, peer_id, exc_info=True)
            return
        (self._ledger or default_ledger()).append(row)

    async def handle_music_call_ack(self, peer_id: str, payload: Dict[str, Any]) -> None:
        """MUSIC_CALL_ACK: the peer has its output (or refused it); the call that waits for it ends
        and its folder goes. Only from a proved key, and only for that peer's own call."""
        from .p2p_manager import peer_proof

        payload = payload if isinstance(payload, dict) else {}
        if peer_proof(getattr(self.p2p_manager, "peers", None), peer_id)[0] is not True:
            logger.warning("Music call ACK from %s ignored: its key is not proved on this connection", peer_id)
            return
        ack = self._music_acks.get((peer_id, payload.get("request_id")))
        if ack is None:
            logger.debug("Music call ACK from %s answers no call of its own; ignored", peer_id)
            return
        status = payload.get("status")
        if not ack.done():
            ack.set_result(status if isinstance(status, str) else "rejected")
        self._end_music_call_mark(peer_id, payload.get("request_id"))

    async def handle_music_call_cancel(self, peer_id: str, payload: Dict[str, Any]) -> None:
        """MUSIC_CALL_CANCEL: the peer gives up its call here. Only from a proved key, and only for
        that peer's own call; the engine job is cancelled at the call's next check, an ACK the call
        waits for ends as refused, and a held call is deleted (ADR-054 D7)."""
        from .p2p_manager import peer_proof

        payload = payload if isinstance(payload, dict) else {}
        if peer_proof(getattr(self.p2p_manager, "peers", None), peer_id)[0] is not True:
            logger.warning("Music call cancel from %s ignored: its key is not proved on this connection", peer_id)
            return
        key = (peer_id, payload.get("request_id"))
        event = self._music_call_cancels.get(key)
        ack = self._music_acks.get(key)
        if event is None and ack is None and key not in self._music_calls_served:
            # A call no longer served here may still be held (D7): the peer gave it up, so it goes.
            request_id = key[1]
            found = None
            if isinstance(request_id, str) and request_id:
                found = await asyncio.to_thread(self._music_folder().lookup, peer_id, request_id)
            if found is None:
                logger.debug("Music call cancel from %s names no call of its own; ignored", peer_id)
                return
            await asyncio.to_thread(self._music_folder().remove, found[0])
            logger.info("Music call %s of %s: the peer cancelled it; its held output is deleted", request_id, peer_id)
            return
        if event is not None:
            event.set()
        if ack is not None and not ack.done():
            ack.set_result("cancelled")
        logger.info("Music call %s of %s: the peer cancelled it", key[1], peer_id)

    # -- the peer's side ------------------------------------------------------------------

    async def request_music_call(self, peer_id: str, *, kind: str, params: Dict[str, Any], seed: int, variant: int,
                                 dest: Any, timeout_s: float, check: Optional[Any] = None,
                                 requested_by: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Make one music call on `peer_id`'s engines and take its output into `dest`:
        `{status: "success", passport, path, bytes}` or `{status: "error", error, call_status?, code?, class?}`.
        `timeout_s` bounds the whole call (`peer_wait_s`); `check` is awaited about once a second and
        may raise to give up (the person's Cancel: MUSIC_CALL_CANCEL, the owner deletes its copy).
        When the node leaves during the call, this waits within the bound and, once the node is back
        on a proved key, asks again with the same request id (D7: the node answers from its call,
        never running it twice); what had arrived is dropped and the output fetched from the start."""
        import uuid
        from pathlib import Path as _Path
        from dpc_protocol.protocol import create_music_call_cancel, create_music_call_request
        from .p2p_manager import peer_proof

        if peer_id not in self.p2p_manager.peers:
            return {"status": "error", "error": f"node {peer_id} is not connected"}
        if peer_proof(self.p2p_manager.peers, peer_id)[0] is not True:
            # Its output becomes a take that names it (`computed_on`): only a proved key may be named.
            return {"status": "error", "error": f"node {peer_id} is not on a connection whose key is proved "
                                                "(direct TLS); music calls go only there"}
        request_id = str(uuid.uuid4())
        key = (peer_id, request_id)
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        dest = _Path(dest)
        entry = {"future": future, "dest": dest, "media": None, "received": set(), "passport": None,
                 "finishing": False}
        self._music_calls_out[key] = entry
        request = create_music_call_request(request_id, kind, params, seed, variant)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + float(timeout_s)
        started_at = datetime.now(timezone.utc)
        t0 = time.monotonic()
        answer: Optional[Dict[str, Any]] = None
        asked_on = self.p2p_manager.peers.get(peer_id)     # the connection the request went on
        gone = False
        try:
            await self.p2p_manager.send_message_to_peer(peer_id, request)
            while not future.done():
                left = deadline - loop.time()
                if left <= 0:
                    answer = {"status": "error", "error": f"node {peer_id} did not finish the call within "
                                                          f"{float(timeout_s):g} s"}
                    return answer
                await asyncio.wait({future}, timeout=min(1.0, left))
                now_on = self.p2p_manager.peers.get(peer_id)
                if not future.done() and now_on is None:
                    gone = True
                elif not future.done() and (gone or now_on is not asked_on) \
                        and peer_proof(self.p2p_manager.peers, peer_id)[0] is True:
                    # Back after a disconnect: what was sent meanwhile is lost, so the call is asked
                    # again and its output, if any, fetched from the start.
                    self._reset_music_call_out(entry)
                    try:
                        await self.p2p_manager.send_message_to_peer(peer_id, request)
                        asked_on, gone = now_on, False
                        logger.info("Music call %s: node %s is back; the call is asked again", request_id, peer_id)
                    except Exception as e:
                        logger.info("Music call %s: asking node %s again failed: %s", request_id, peer_id, e)
                        gone = True
                if check is not None and not future.done():
                    await check()
            answer = future.result()
            if answer.get("status") == "success":
                self._record_consumed_music_call(peer_id=peer_id, request_id=request_id, kind=kind,
                                                 passport=answer.get("passport") or {}, started_at=started_at,
                                                 duration_s=max(0.0, time.monotonic() - t0),
                                                 requested_by=requested_by)
            return answer
        finally:
            self._music_calls_out.pop(key, None)
            if not future.done() and peer_id in self.p2p_manager.peers:
                # Given up here with no answer from the owner (Cancel, our bound): free its engine (S3).
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(self.p2p_manager.send_message_to_peer(
                        peer_id, create_music_call_cancel(request_id)), timeout=5.0)
            if answer is None or answer.get("status") != "success":
                with contextlib.suppress(OSError):
                    dest.unlink(missing_ok=True)

    @staticmethod
    def _reset_music_call_out(entry: Dict[str, Any]) -> None:
        """Forget what had arrived of a call's output, so the node's next MUSIC_CALL_RESULT is taken."""
        entry.update(media=None, received=set(), passport=None, finishing=False)
        entry.pop("running", None)
        with contextlib.suppress(OSError):
            with open(entry["dest"], "wb"):
                pass

    def _record_consumed_music_call(self, *, peer_id: str, request_id: str, kind: str, passport: Dict[str, Any],
                                    started_at: datetime, duration_s: float,
                                    requested_by: Optional[Dict[str, Any]]) -> None:
        """The consumed row of a music call (ADR-054 D6, `route` peer, `served_by` the owner, unpriced
        per Q4): under the agent that asked for the job, or, for a job this node's person asked for
        (`person` in the job), as caller kind `owner` with no caller id."""
        from .node_ledger import OWNER_CALLER_KIND
        from .p2p_manager import peer_proof

        who = requested_by if isinstance(requested_by, dict) else {}
        by_agent = who.get("kind") == "agent" and bool(who.get("agent_id"))
        proved, connection_type = peer_proof(getattr(self.p2p_manager, "peers", None), peer_id)
        try:
            row = usage_row(
                request_id=request_id, caller=str(who["agent_id"]) if by_agent else None,
                caller_kind="agent" if by_agent else OWNER_CALLER_KIND,
                alias=MUSIC_CALL_ALIAS_PREFIX + kind, model=_music_model_of(passport), route="peer",
                prompt_tokens=None, completion_tokens=None, thinking_tokens=None, counts_source="ours",
                started_at=started_at, duration_s=duration_s, billing="subscription",
                cost_unpriced_reason=MUSIC_UNPRICED_REASON, served_by=peer_id,
                conversation_id=who.get("conversation_id") if isinstance(who.get("conversation_id"), str) else None,
                peer_proved=proved, peer_connection_type=connection_type,
            )
        except Exception:
            logger.error("Usage row for music call %s on %s was not built", request_id, peer_id, exc_info=True)
            return
        (self._ledger or default_ledger()).append(row)

    async def handle_music_call_status(self, peer_id: str, payload: Dict[str, Any]) -> None:
        """MUSIC_CALL_STATUS from the node asked: `running` is noted; a refusal or a failure ends the call."""
        from dpc_protocol.protocol import MUSIC_CALL_RUNNING, MUSIC_CALL_STATUSES

        payload = payload if isinstance(payload, dict) else {}
        entry = self._music_calls_out.get((peer_id, payload.get("request_id")))
        if entry is None:
            logger.debug("Music call status from %s answers no call of ours; ignored", peer_id)
            return
        status = payload.get("status")
        if status not in MUSIC_CALL_STATUSES:
            return
        if status == MUSIC_CALL_RUNNING:
            entry["running"] = True
            return
        error = payload.get("error") if isinstance(payload.get("error"), str) else status
        out: Dict[str, Any] = {"status": "error", "call_status": status, "error": error[:300]}
        for field in ("code", "class"):
            if isinstance(payload.get(field), str):
                out[field] = payload[field][:64]
        if not entry["future"].done():
            entry["future"].set_result(out)

    def _end_music_call_out(self, entry: Dict[str, Any], result: Dict[str, Any]) -> None:
        if not entry["future"].done():
            entry["future"].set_result(result)

    async def handle_music_call_result(self, peer_id: str, payload: Dict[str, Any]) -> None:
        """MUSIC_CALL_RESULT: the passport and the media its chunks come in, taken only for a call of
        ours to that node; a passport that fails the privacy check or media out of bounds ends the call."""
        import re
        from dpc_protocol.protocol import MUSIC_ACK_REJECTED, create_music_call_ack
        from .music import provenance as prov
        from .music.peer_calls import MEDIA_FORMAT, MEDIA_MAX_BYTES

        payload = payload if isinstance(payload, dict) else {}
        entry = self._music_calls_out.get((peer_id, payload.get("request_id")))
        if entry is None or entry["media"] is not None:
            logger.debug("Music call result from %s answers no call of ours waiting for one; ignored", peer_id)
            return
        passport, media = payload.get("passport"), payload.get("media")
        problem = None
        if not isinstance(passport, dict) or not isinstance(media, dict):
            problem = "the result has no passport or media"
        else:
            size, chunk, chunks = media.get("bytes"), media.get("chunk_bytes"), media.get("chunks")
            if not (isinstance(media.get("media_id"), str) and 0 < len(media["media_id"]) <= 64
                    and media.get("format") == MEDIA_FORMAT
                    and isinstance(size, int) and not isinstance(size, bool) and 0 < size <= MEDIA_MAX_BYTES
                    and isinstance(chunk, int) and not isinstance(chunk, bool) and 0 < chunk <= 4 * 1024 * 1024
                    and chunks == -(-size // chunk)
                    and isinstance(media.get("sha256"), str) and re.fullmatch(r"sha256:[0-9a-f]{64}", media["sha256"])):
                problem = "the media it announces is out of bounds"
            else:
                try:
                    text = prov.compact_json(passport)
                    if len(text.encode("utf-8")) > prov.MAX_BYTES:
                        problem = "its passport is too large"
                    else:
                        prov.check_privacy(text)
                except prov.PrivacyError:
                    problem = "its passport failed the privacy check"
                except (TypeError, ValueError):
                    problem = "its passport is not JSON"
        if problem:
            logger.warning("Music call result from %s refused: %s", peer_id, problem)
            media_id = media.get("media_id") if isinstance(media, dict) and isinstance(media.get("media_id"), str) else ""
            with contextlib.suppress(Exception):
                await self.p2p_manager.send_message_to_peer(
                    peer_id, create_music_call_ack(payload["request_id"], media_id[:64], MUSIC_ACK_REJECTED))
            self._end_music_call_out(entry, {"status": "error", "error": f"node {peer_id} sent an output this node "
                                                                         f"refused: {problem}"})
            return
        try:
            entry["dest"].parent.mkdir(parents=True, exist_ok=True)
            with open(entry["dest"], "wb") as fh:
                fh.truncate(size)
        except OSError as exc:
            self._end_music_call_out(entry, {"status": "error", "error": f"the output could not be written here: {exc}"})
            return
        entry["passport"], entry["media"] = passport, dict(media)

    async def handle_music_media_chunk(self, peer_id: str, payload: Dict[str, Any]) -> None:
        """MUSIC_MEDIA_CHUNK: one piece of an announced output, written at its place; the last one is
        checked against the announced hash and answered with MUSIC_CALL_ACK."""
        import base64
        import binascii
        from dpc_protocol.protocol import MUSIC_ACK_RECEIVED, MUSIC_ACK_REJECTED, create_music_call_ack
        from .music.runner import _file_sha256

        payload = payload if isinstance(payload, dict) else {}
        request_id = payload.get("request_id")
        entry = self._music_calls_out.get((peer_id, request_id))
        media = entry.get("media") if entry is not None else None
        if media is None or payload.get("media_id") != media["media_id"] or entry["finishing"]:
            return
        index = payload.get("index")
        if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < media["chunks"] \
                or index in entry["received"]:
            return
        try:
            data = base64.b64decode(payload.get("data") or "", validate=True)
        except (binascii.Error, ValueError, TypeError):
            data = None
        want = media["chunk_bytes"] if index < media["chunks"] - 1 else media["bytes"] - index * media["chunk_bytes"]
        if data is None or len(data) != want:
            logger.warning("Music call %s from %s: chunk %s is malformed; the output is refused", request_id,
                           peer_id, index)
            entry["finishing"] = True
            with contextlib.suppress(Exception):
                await self.p2p_manager.send_message_to_peer(
                    peer_id, create_music_call_ack(request_id, media["media_id"], MUSIC_ACK_REJECTED))
            self._end_music_call_out(entry, {"status": "error", "error": f"node {peer_id} sent a malformed chunk"})
            return
        with open(entry["dest"], "r+b") as fh:
            fh.seek(index * media["chunk_bytes"])
            fh.write(data)
        entry["received"].add(index)
        if len(entry["received"]) < media["chunks"]:
            return
        entry["finishing"] = True
        sha = await asyncio.to_thread(_file_sha256, entry["dest"])
        ok = sha == media["sha256"]
        try:
            await self.p2p_manager.send_message_to_peer(peer_id, create_music_call_ack(
                request_id, media["media_id"], MUSIC_ACK_RECEIVED if ok else MUSIC_ACK_REJECTED, sha))
        except Exception as e:
            logger.warning("Music call %s: the ACK to %s was not sent: %s", request_id, peer_id, e)
        if ok:
            self._end_music_call_out(entry, {"status": "success", "passport": entry["passport"],
                                             "path": entry["dest"], "bytes": media["bytes"]})
        else:
            self._end_music_call_out(entry, {"status": "error", "error": f"the output from node {peer_id} does not "
                                                                         "match its hash"})

    # ─────────────────────────────────────────────────────────────
    # File transfer coordination (Phase C Step 5 Batch 2)
    # ─────────────────────────────────────────────────────────────

    async def send_file(self, node_id: str, file_path: str, file_size_bytes: int = None, text: str = ""):
        """Send a file to a peer via P2P file transfer.

        `text` is what the person wrote with the file: it rides the FILE_OFFER and
        is the text of the one message each side records once the peer has the
        file (FileCompleteHandler here, the receive there).

        The file goes with its author's signed description (ADR-047 phase 1),
        made for this recipient (`sign_description`); a node without a key
        sends the offer without one, as before.
        """
        from pathlib import Path

        file = Path(file_path)
        if not file.exists():
            raise FileNotFoundError(f"File not found: {file_path}")

        transfer_id = await self.service.file_transfer_manager.send_file(
            node_id, file, text=(text or "").strip() or None, sign_description=True
        )

        size_bytes = file.stat().st_size
        return {
            "transfer_id": transfer_id,
            "status": "pending",
            "filename": file.name,
            "size_bytes": size_bytes
        }

    async def accept_file_transfer(self, transfer_id: str, remember: bool = False):
        """Accept an incoming file transfer offer.

        `remember` is the dialog's "always allow files from this peer" on an
        offer that was put to the user: it writes the sender's node entry and
        accepts the sender's other waiting offers that an allowed sender's are
        taken without a question (`taken_when_allowed`). An ordinary one-to-one
        file of another message keeps its own question: the person may not have
        seen it yet, the card shows one message at a time.
        """
        manager = self.service.file_transfer_manager
        transfer = manager.active_transfers.get(transfer_id)
        if not transfer:
            raise ValueError(f"Unknown transfer: {transfer_id}")
        if transfer.direction != "download":
            raise ValueError(f"Transfer {transfer_id} is not a download")

        result: Dict[str, Any] = {"transfer_id": transfer_id, "status": "accepted"}
        waiting: List[Any] = []
        # The person has answered: the offer's deadline stops before the answer
        # (a save, a send) is acted on, so it cannot expire under its own accept.
        manager.mark_answered(transfer)
        if remember:
            remembered, message = await self._allow_files_from(transfer.node_id)
            result["remembered"] = remembered
            if remembered:
                waiting = [
                    t for t in manager.active_transfers.values()
                    if t is not transfer and t.direction == "download"
                    and t.node_id == transfer.node_id and t.awaiting_permission
                    and t.taken_when_allowed
                ]
            else:
                result["remember_error"] = message

        for accepted in [transfer, *waiting]:
            manager.mark_answered(accepted)  # all of them, before the first send yields
        for accepted in [transfer, *waiting]:
            await self.start_accepted_download(accepted)
        if waiting:
            result["also_accepted"] = [t.transfer_id for t in waiting]
        return result

    async def start_accepted_download(self, transfer: Any) -> None:
        """Send FILE_ACCEPT for an offer the person has taken, and show it as a transfer."""
        manager = self.service.file_transfer_manager
        transfer.awaiting_permission = False
        await self.p2p_manager.send_message_to_peer(transfer.node_id, {
            "command": "FILE_ACCEPT",
            "payload": {"transfer_id": transfer.transfer_id}
        })
        # From here a silence with chunks missing is noticed and re-asked
        manager.begin_receiving(transfer.transfer_id)
        started = {
            "transfer_id": transfer.transfer_id,
            "node_id": transfer.node_id,
            "sender_name": (self.service.peer_metadata.get(transfer.node_id) or {}).get("name") or transfer.node_id,
            "filename": transfer.filename,
            "size_bytes": transfer.size_bytes,
            "direction": "download",
            "total_chunks": transfer.total_chunks,
        }
        if transfer.group_id:
            started["group_id"] = transfer.group_id
            if transfer.sender_node_id:
                started["sender_node_id"] = transfer.sender_node_id
        await self.service.local_api.broadcast_event("file_transfer_started", started)

    async def answer_file_offers(
        self, accept: Optional[List[str]] = None, reject: Optional[List[str]] = None,
        accept_listed: Optional[List[int]] = None, reject_listed: Optional[List[int]] = None,
        remember: bool = False,
    ) -> Dict[str, Any]:
        """The person's one answer to the files of a message.

        `accept` and `reject` are transfer ids of open offers; the `_listed` pair are
        `attachment_index`es of files the question showed that the sender has not
        offered yet, answered when their offer comes (managers/offer_answers.py).
        `remember` is "always allow files from this peer" (`accept_file_transfer`).
        An offer that lapsed under the click is named in `gone`.
        """
        manager = self.service.file_transfer_manager

        def open_offer(transfer_id: str) -> Any:
            transfer = manager.active_transfers.get(transfer_id)
            return transfer if transfer is not None and transfer.direction == "download" else None

        accept, reject = list(dict.fromkeys(accept or [])), list(dict.fromkeys(reject or []))
        gone = [tid for tid in [*accept, *reject] if open_offer(tid) is None]
        accept = [tid for tid in accept if tid not in gone]
        reject = [tid for tid in reject if tid not in gone and tid not in accept]

        anchor = next((open_offer(tid) for tid in [*accept, *reject]), None)
        if anchor is not None:
            for indexes, answer, open_ids in ((accept_listed, ACCEPTED, accept), (reject_listed, REJECTED, reject)):
                kept = manager.offer_answers.answer_listed(anchor, list(indexes or []), answer)
                # Offered between the question's last redraw and the click: the same
                # file of the same list, so the answer is about this offer.
                open_ids += [
                    t.transfer_id for t in manager.active_transfers.values()
                    if anchor.attachment_list and t.direction == "download"
                    and t.attachment_index in (indexes or [])
                    and t.attachment_index not in kept
                    and (t.node_id, t.group_id, t.bundle_message_id, t.attachment_list)
                    == (anchor.node_id, anchor.group_id, anchor.bundle_message_id, anchor.attachment_list)
                    and t.answer_timer is not None and t.transfer_id not in accept + reject]
        for tid in [*accept, *reject]:
            manager.mark_answered(open_offer(tid))  # every clock, before the first send yields

        result: Dict[str, Any] = {"status": "success", "accepted": [], "rejected": [], "gone": gone}
        failed: Dict[str, str] = {}
        # Refused first: "always allow" also takes this sender's other waiting offers.
        for tid in reject:
            try:
                await self.cancel_file_transfer(tid, USER_REJECTED_REASON)
                result["rejected"].append(tid)
            except Exception as e:  # noqa: BLE001 - one file's failure ends only its own answer
                failed[tid] = str(e)
        for tid in accept:
            if tid in result["accepted"]:
                continue
            try:
                answer = await self.accept_file_transfer(tid, remember=remember)
            except Exception as e:  # noqa: BLE001 - as above
                failed[tid] = str(e)
                continue
            result["accepted"] += [tid, *answer.get("also_accepted", [])]
            if remember:
                result["remembered"] = answer["remembered"]
                if "remember_error" in answer:
                    result["remember_error"] = answer["remember_error"]
                remember = False  # written once; the rest are plain accepts
        if failed:
            result["failed"] = failed
        return result

    async def _allow_files_from(self, node_id: str) -> tuple:
        """Write `file_transfer.nodes.<node_id>` = allow through the editor's own
        save, so it is validated, shown and revocable in Firewall > File Transfer
        and `firewall_rules_updated` reaches the UI. Limits are the
        proved-connection entry's. An existing node entry is left as it is."""
        rules = self.service.firewall.get_rules_as_dict()
        file_transfer = rules.setdefault("file_transfer", {})
        nodes = file_transfer.setdefault("nodes", {})
        if nodes.get(node_id):
            return True, "node entry already present"
        limits = file_transfer.get(FILE_TRANSFER_PROVED_CONNECTION_KEY)
        if not isinstance(limits, dict):
            limits = FILE_TRANSFER_PROVED_CONNECTION_DEFAULT
        entry = {"file_transfer.allow": "allow"}
        for key in ("file_transfer.max_size_mb", "file_transfer.allowed_mime_types"):
            if key in limits:
                entry[key] = deepcopy(limits[key])
        nodes[node_id] = entry
        saved = await self.service.save_firewall_rules(rules)
        if saved.get("status") != "success":
            logger.warning("Could not remember file sender %s: %s", node_id, saved.get("message"))
            return False, saved.get("message") or "save failed"
        logger.info("Files from %s are allowed from now on (node entry written)", node_id)
        return True, saved.get("message")

    async def cancel_file_transfer(self, transfer_id: str, reason: str = "user_cancelled"):
        """Cancel an active file transfer."""
        transfer = self.service.file_transfer_manager.active_transfers.get(transfer_id)
        await self.service.file_transfer_manager.cancel_transfer(transfer_id, reason)

        if transfer:
            await self.service.local_api.broadcast_event("file_transfer_cancelled", {
                "transfer_id": transfer_id,
                "node_id": transfer.node_id,
                "filename": transfer.filename,
                "direction": transfer.direction,
                "reason": reason,
                "status": "cancelled",
                **({"status_noted": True} if transfer.status_noted else {}),
            })
        return {"transfer_id": transfer_id, "status": "cancelled", "reason": reason}

    # ─────────────────────────────────────────────────────────────
    # Outgoing P2P requests (Phase C Step 5 Batch 3)
    # ─────────────────────────────────────────────────────────────

    async def request_inference_from_peer(
        self, peer_id: str, prompt: str, model: str = None, provider: str = None,
        images: list = None, reasoning_effort: str = None, timeout: float = 1200.0,
        messages: list = None, system: Any = None, tools: list = None,
        on_chunk: Optional[Any] = None, request_id: Optional[str] = None,
        max_tokens: Optional[int] = None,
    ) -> str:
        """Request remote inference from a specific peer.

        `prompt` is required whatever else travels, and a caller that has
        `messages` must render it from those same turns: that is what lets an
        older host answer this request at all (DPTP §3.4).

        `on_chunk` is called with each REMOTE_INFERENCE_CHUNK's delta as the
        host makes the answer; asking for it is what sets `stream` on the wire.
        A host that ignores the field sends no chunk and the whole answer
        arrives in the response as before, so a caller builds its text from the
        response, never from what it was handed here.

        `request_id` is minted here only when the caller supplies none: a door
        that has already shown an id to its own client passes it in, and the
        frame, the future, the chunk registry and both rows carry that one.

        `max_tokens` is the longest answer the caller asks for (DPTP v1.14); the
        host lowers it to its own ceiling, and an older host ignores it.
        `timeout` is this node's wait for the answer and never travels.
        """
        import uuid
        from dpc_protocol.protocol import create_remote_inference_request

        logger.debug("Requesting inference from peer: %s (images: %s)", peer_id, 'yes' if images else 'no')

        if peer_id not in self.p2p_manager.peers:
            raise ConnectionError(f"Peer {peer_id} is not connected")

        try:
            request_id = request_id or str(uuid.uuid4())
            response_future = asyncio.Future()
            self.service._pending_inference_requests[request_id] = response_future
            if on_chunk is not None:
                self.service._pending_inference_chunks[request_id] = on_chunk

            request_message = create_remote_inference_request(
                request_id=request_id, prompt=prompt,
                model=model, provider=provider, images=images,
                reasoning_effort=reasoning_effort,
                messages=messages, system=system, tools=tools,
                stream=on_chunk is not None, max_tokens=max_tokens,
            )
            await self.p2p_manager.send_message_to_peer(peer_id, request_message)

            try:
                result = await asyncio.wait_for(response_future, timeout=timeout)
                logger.info("Received inference result from %s", peer_id)
                return result
            except asyncio.TimeoutError:
                logger.warning("Timeout waiting for inference from %s", peer_id)
                raise TimeoutError(f"Inference request to {peer_id} timed out after {timeout}s")
            finally:
                self.service._pending_inference_requests.pop(request_id, None)
                self.service._pending_inference_chunks.pop(request_id, None)
        except PeerRefused as e:
            # The host's answer, not a failure of this node: its words and its
            # code, no traceback. The caller decides what the refusal means — a
            # guest agent waits out `provider_loading`, the gateway maps
            # the code to a status — and logs at the level that deserves.
            logger.info(
                "Host %s refused the inference request: %s (code %s)",
                peer_id, e, e.code or "none",
            )
            raise
        except Exception as e:
            logger.error("Error requesting inference from %s: %s", peer_id, e, exc_info=True)
            raise

    async def request_transcription_from_peer(
        self, peer_id: str, audio_base64: str, mime_type: str,
        model: str = None, provider: str = None, language: str = "auto",
        task: str = "transcribe", timeout: float = 120.0
    ) -> Dict[str, any]:
        """Request remote transcription from a specific peer."""
        import uuid
        from dpc_protocol.protocol import create_remote_transcription_request

        logger.debug("Requesting transcription from peer: %s (mime_type: %s, language: %s)", peer_id, mime_type, language)

        if peer_id not in self.p2p_manager.peers:
            raise ConnectionError(f"Peer {peer_id} is not connected")

        try:
            request_id = str(uuid.uuid4())
            response_future = asyncio.Future()
            self.service._pending_transcription_requests[request_id] = response_future

            request_message = create_remote_transcription_request(
                request_id=request_id, audio_base64=audio_base64,
                mime_type=mime_type, model=model, provider=provider,
                language=language, task=task
            )
            await self.p2p_manager.send_message_to_peer(peer_id, request_message)

            try:
                result = await asyncio.wait_for(response_future, timeout=timeout)
                logger.info("Received transcription result from %s: %d chars", peer_id, len(result.get("text", "")))
                return result
            except asyncio.TimeoutError:
                logger.warning("Timeout waiting for transcription from %s", peer_id)
                raise TimeoutError(f"Transcription request to {peer_id} timed out after {timeout}s")
            finally:
                self.service._pending_transcription_requests.pop(request_id, None)
        except PeerRefused as e:
            logger.info(
                "Host %s refused the transcription request: %s (code %s)",
                peer_id, e, e.code or "none",
            )
            raise
        except Exception as e:
            logger.error("Error requesting transcription from %s: %s", peer_id, e, exc_info=True)
            raise

    async def aggregate_contexts(self, query: str, peer_ids: list = None) -> dict:
        """Aggregate contexts from local user and connected peers."""
        from dpc_protocol.pcm_core import PersonalContext

        contexts = {}
        contexts[self.p2p_manager.node_id] = self.p2p_manager.local_context

        if peer_ids is None:
            peer_ids = list(self.p2p_manager.peers.keys())

        if peer_ids:
            tasks = [self.service._request_context_from_peer(peer_id, query) for peer_id in peer_ids]
            results = await asyncio.gather(*tasks, return_exceptions=True)
            for peer_id, result in zip(peer_ids, results):
                if isinstance(result, PersonalContext):
                    contexts[peer_id] = result
                elif result is not None:
                    logger.error("Error getting context from %s: %s", peer_id, result)

        return contexts
