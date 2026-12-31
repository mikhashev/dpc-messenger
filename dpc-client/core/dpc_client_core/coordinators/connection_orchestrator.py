"""
Connection Orchestrator - 6-Tier Fallback Logic (Phase 6)

This module implements the connection orchestrator that coordinates the 6-tier
fallback hierarchy for establishing peer connections:

Priority 1: IPv6 direct connection (no NAT) → 40%+ networks
Priority 2: IPv4 direct connection (local/port forward) → Local network
Priority 3: Hub WebRTC (existing STUN/TURN) → When Hub available
Priority 4: DHT-coordinated UDP hole punching → 60-70% NAT (Hub-independent)
Priority 5: Volunteer relay nodes → 100% NAT (Hub-independent)
Priority 6: Gossip store-and-forward → Disaster fallback

Key Innovation: Hub becomes optional. When Hub unavailable (offline mode,
censorship, disaster), system falls back to fully decentralized alternatives.
"""

import asyncio
import logging
from typing import Optional, List, TYPE_CHECKING

from ..connection_strategies.base import ConnectionStrategy, StrategyNotApplicableError
from ..connection_strategies.ipv6_direct import IPv6DirectStrategy
from ..connection_strategies.ipv4_direct import IPv4DirectStrategy
from ..connection_strategies.hub_webrtc import HubWebRTCStrategy
from ..connection_strategies.udp_hole_punch import UDPHolePunchStrategy
from ..connection_strategies.volunteer_relay import VolunteerRelayStrategy
from ..connection_strategies.gossip_store_forward import GossipStoreForwardStrategy
from ..own_addresses import answering_first
from ..peer_cache import addresses_to_try, dial_in_order

if TYPE_CHECKING:
    from ..p2p_manager import P2PManager
    from ..dht.manager import DHTManager
    from ..hub_client import HubClient
    from ..models.peer_endpoint import PeerEndpoint
    from ..managers.hole_punch_manager import HolePunchManager
    from ..managers.relay_manager import RelayManager
    from ..managers.gossip_manager import GossipManager

logger = logging.getLogger(__name__)

# The tiers a dial over the cached addresses already covers.
_DIRECT_TIERS = (IPv6DirectStrategy.name, IPv4DirectStrategy.name)


class ConnectionFailedError(Exception):
    """Raised when all connection strategies have been exhausted."""
    pass


class ConnectionOrchestrator:
    """
    Intelligent connection strategy orchestrator with 6-tier fallback.

    Coordinates multiple connection strategies and tries them in priority order
    until one succeeds. Strategies can be added/removed dynamically.

    Attributes:
        p2p_manager: P2P connection manager (for direct TLS connections)
        dht_manager: DHT manager (for peer discovery and endpoint lookup)
        hub_client: Hub client (for WebRTC signaling, optional)
        hole_punch_manager: Hole punch manager (for UDP NAT traversal, optional)
        relay_manager: Relay manager (for volunteer relay fallback, optional)
        gossip_manager: Gossip manager (for store-and-forward fallback, optional)
        strategies: List of connection strategies (sorted by priority)

    Example:
        >>> orchestrator = ConnectionOrchestrator(
        ...     p2p_manager=p2p_manager,
        ...     dht_manager=dht_manager,
        ...     hub_client=hub_client
        ... )
        >>> connection = await orchestrator.connect("dpc-node-abc123")
        >>> print(f"Connected via {connection.strategy_used}")
    """

    def __init__(
        self,
        p2p_manager: "P2PManager",
        dht_manager: "DHTManager",
        hub_client: Optional["HubClient"] = None,
        hole_punch_manager: Optional["HolePunchManager"] = None,
        relay_manager: Optional["RelayManager"] = None,
        gossip_manager: Optional["GossipManager"] = None
    ):
        """
        Initialize connection orchestrator.

        Args:
            p2p_manager: P2P connection manager
            dht_manager: DHT manager for peer discovery
            hub_client: Hub client (optional, for WebRTC)
            hole_punch_manager: Hole punch manager (optional, for UDP hole punching)
            relay_manager: Relay manager (optional, for volunteer relay fallback)
            gossip_manager: Gossip manager (optional, for store-and-forward fallback)
        """
        self.p2p_manager = p2p_manager
        self.dht_manager = dht_manager
        self.hub_client = hub_client
        self.hole_punch_manager = hole_punch_manager
        self.relay_manager = relay_manager
        self.gossip_manager = gossip_manager

        # Initialize strategies (sorted by priority)
        self.strategies: List[ConnectionStrategy] = [
            IPv6DirectStrategy(),           # Priority 1 (always try first)
            IPv4DirectStrategy(),           # Priority 2 (local network)
            HubWebRTCStrategy(),            # Priority 3 (existing STUN/TURN via Hub)
            UDPHolePunchStrategy(),         # Priority 4 (DHT hole punching - Hub-independent)
            VolunteerRelayStrategy(),       # Priority 5 (volunteer relays - 100% NAT coverage)
            GossipStoreForwardStrategy(),   # Priority 6 (store-and-forward - disaster fallback)
        ]

        # Sort by priority (lowest number = highest priority)
        self.strategies.sort(key=lambda s: s.priority)

        # Statistics
        self.stats = {
            "total_attempts": 0,
            "successful_connections": 0,
            "failed_connections": 0,
            "strategy_usage": {},  # Track which strategies succeed
        }

        logger.info(
            "ConnectionOrchestrator initialized with %d strategies",
            len(self.strategies)
        )

    async def connect(self, node_id: str, timeout: float = 30.0):
        """
        Attempt connection using fallback hierarchy.

        Tries strategies in priority order until one succeeds or all fail.

        Args:
            node_id: Target node identifier
            timeout: Overall timeout for all strategies (seconds)

        Returns:
            PeerConnection instance on success

        Raises:
            ConnectionFailedError: If all strategies exhausted

        Example:
            >>> try:
            ...     connection = await orchestrator.connect("dpc-node-abc123")
            ...     print(f"Connected via {connection.strategy_used}")
            ... except ConnectionFailedError as e:
            ...     print(f"All strategies failed: {e}")
        """
        # Every strategy below dials through here — DHT, cache, hole punch,
        # relay and gossip included — so one refusal covers them all.
        refuse = getattr(self.p2p_manager, "refuse_if_blocked", None)
        if callable(refuse) and refuse(node_id, "connection orchestrator") is True:
            raise ConnectionFailedError(f"{node_id} is blocked. Unblock it first to connect.")

        self.stats["total_attempts"] += 1
        logger.info("Connecting to %s (timeout=%ds)", node_id[:20], timeout)

        # Step 1: Query DHT for peer endpoints
        logger.debug("Querying DHT for peer endpoints")
        endpoints = await self.dht_manager.find_peer_full(node_id)
        start_time = asyncio.get_running_loop().time()
        tried_direct = False

        if not endpoints:
            logger.warning("Peer %s not found in DHT", node_id[:20])
            # Fall back to peer cache when DHT routing table is empty (e.g., freshly started client)
            cached = self.p2p_manager.peer_cache.get_peer(node_id)
            # The endpoint remembered for a peer is the source address of its
            # inbound connection, which behind a shared NAT is our own door: the
            # dial then completes a TLS handshake with this node and reports a
            # connected peer that is not there.
            # Warn, do not refuse. Behind a shared exit the address that reaches
            # a peer IS our own external address — measured on this pair, where
            # refusing blocked the one cached path to a node that was reachable
            # through it. The dial settles it instead: reaching ourselves returns
            # our own node_id, and the HELLO_ACK comparison rejects that already.
            own = getattr(self.p2p_manager, "own_addresses", None)
            candidates = await answering_first(addresses_to_try(cached, own)) if cached else []
            for entry in candidates:
                if own and own.contains(entry["ip"]):
                    logger.warning(
                        "Cached endpoint for %s is also this node's own address %s — "
                        "dialling anyway; a self-dial will be caught by the node id it answers with",
                        node_id[:20], entry["ip"],
                    )
            if candidates:
                logger.info(
                    "Using %d cached address(es) for %s (DHT empty)",
                    len(candidates), node_id[:20],
                )
                connection = await self._dial_cached_addresses(node_id, candidates, timeout)
                if connection is not None:
                    return connection
                # The direct tiers have now been tried on every cached address;
                # the rest still need an endpoint, as they had before the list.
                tried_direct = True
                from ..models.peer_endpoint import PeerEndpoint, IPv4Info
                # An answered address before an advertised local_addresses hint.
                answered = [e for e in candidates if not e.get("dial_timeout_s")] or candidates
                first = next((e for e in answered if ":" not in e["ip"]), answered[0])
                endpoints = PeerEndpoint(
                    schema_version="1.0",
                    node_id=node_id,
                    ipv4=IPv4Info(local=f"{first['ip']}:{first['port']}"),
                )
            else:
                self.stats["failed_connections"] += 1
                raise ConnectionFailedError(f"Peer {node_id[:20]} not found in DHT or peer cache")

        logger.info(
            "Found peer %s endpoints (IPv6=%s, relay=%s, punch=%s)",
            node_id[:20],
            "yes" if endpoints.has_ipv6() else "no",
            "yes" if endpoints.supports_relay() else "no",
            "yes" if endpoints.supports_hole_punching() else "no"
        )

        # Step 2: Try strategies in priority order
        last_error = None

        for strategy in self.strategies:
            if tried_direct and strategy.name in _DIRECT_TIERS:
                continue
            # Check timeout
            elapsed = asyncio.get_running_loop().time() - start_time
            remaining = timeout - elapsed

            if remaining <= 0:
                logger.warning("Overall connection timeout exceeded")
                break

            # Check if strategy is applicable
            if not strategy.is_applicable(endpoints):
                logger.debug(
                    "Strategy %s not applicable for peer %s",
                    strategy.name, node_id[:20]
                )
                continue

            # Attempt connection with strategy
            try:
                logger.info(
                    "Trying strategy %s (priority=%d, timeout=%.1fs)",
                    strategy.name, strategy.priority, min(strategy.timeout, remaining)
                )

                connection = await asyncio.wait_for(
                    strategy.connect(node_id, endpoints, self),
                    timeout=min(strategy.timeout, remaining)
                )

                # Success!
                logger.info("Connected to %s via %s", node_id[:20], strategy.name)

                # Update statistics
                self.stats["successful_connections"] += 1
                if strategy.name not in self.stats["strategy_usage"]:
                    self.stats["strategy_usage"][strategy.name] = 0
                self.stats["strategy_usage"][strategy.name] += 1

                # Store strategy used (for diagnostics)
                connection.strategy_used = strategy.name
                if strategy.name not in ("ipv4_direct", "ipv6_direct", "hub_webrtc"):
                    connection.supports_file_bundles = False
                    core_ref = getattr(self.p2p_manager, "_core_service_ref", None)
                    if core_ref is not None and hasattr(core_ref, "set_peer_metadata"):
                        core_ref.set_peer_metadata(node_id, file_bundles=False)
                    if strategy.name != "gossip_store_forward":
                        try:
                            from dpc_protocol.protocol import create_hello_message
                            hello_msg = create_hello_message(
                                self.p2p_manager.node_id,
                                getattr(self.p2p_manager, "display_name", None),
                                getattr(self.p2p_manager, "username", None),
                                reply_expected=True,
                            )
                            if hasattr(connection, "send_message"):
                                await connection.send_message(hello_msg)
                            elif hasattr(connection, "send"):
                                await connection.send(hello_msg)
                        except Exception as e:  # noqa: BLE001
                            logger.debug("Post-connect HELLO skipped for %s (%s): %s", node_id[:20], strategy.name, e)

                return connection

            except StrategyNotApplicableError as e:
                logger.debug("Strategy %s not applicable: %s", strategy.name, e)
                continue
            except asyncio.TimeoutError:
                logger.warning(
                    "Strategy %s timeout for peer %s",
                    strategy.name, node_id[:20]
                )
                last_error = f"{strategy.name} timeout"
            except Exception as e:
                logger.warning(
                    "Strategy %s failed for peer %s: %s",
                    strategy.name, node_id[:20], e
                )
                last_error = f"{strategy.name}: {e}"

        # All strategies exhausted
        logger.error("All strategies exhausted for peer %s", node_id[:20])
        self.stats["failed_connections"] += 1

        raise ConnectionFailedError(
            f"All connection strategies failed for {node_id[:20]}: {last_error}"
        )

    async def _dial_cached_addresses(self, node_id: str, candidates: list, timeout: float):
        """Dial the peer's cached addresses in order; the connection, or None."""
        async def _dial(ip, port, budget):
            return await self.p2p_manager.connect_directly(ip, port, node_id, timeout=budget)

        connection, entry, error = await dial_in_order(
            _dial, candidates, total_timeout=min(timeout, IPv4DirectStrategy.timeout)
        )
        if connection is None:
            logger.info("No cached address of %s answered: %s", node_id[:20], error)
            return None
        name = IPv6DirectStrategy.name if ":" in entry["ip"] else IPv4DirectStrategy.name
        logger.info("Connected to %s via %s on a cached address", node_id[:20], name)
        self.stats["successful_connections"] += 1
        self.stats["strategy_usage"][name] = self.stats["strategy_usage"].get(name, 0) + 1
        connection.strategy_used = name
        return connection

    def get_stats(self) -> dict:
        """
        Get orchestrator statistics.

        Returns:
            Dictionary with connection stats and strategy usage

        Example:
            >>> stats = orchestrator.get_stats()
            >>> print(f"Success rate: {stats['successful_connections'] / stats['total_attempts']:.1%}")
            >>> print(f"Most used strategy: {max(stats['strategy_usage'], key=stats['strategy_usage'].get)}")
        """
        return {
            **self.stats,
            "active_strategies": [s.name for s in self.strategies],
        }

    def get_state(self) -> dict:
        """Snapshot of orchestrator state for CoreService.get_state()."""
        return {
            **self.get_stats(),
            "strategy_count": len(self.strategies),
            "hub_available": self.hub_client is not None,
            "hole_punch_available": self.hole_punch_manager is not None,
            "relay_available": self.relay_manager is not None,
            "gossip_available": self.gossip_manager is not None,
        }

    def add_strategy(self, strategy: ConnectionStrategy):
        """
        Add a new connection strategy.

        Strategies are automatically sorted by priority.

        Args:
            strategy: ConnectionStrategy instance to add

        Example:
            >>> orchestrator.add_strategy(HubWebRTCStrategy())
        """
        self.strategies.append(strategy)
        self.strategies.sort(key=lambda s: s.priority)
        logger.info("Added strategy %s (priority=%d)", strategy.name, strategy.priority)

    def remove_strategy(self, strategy_name: str):
        """
        Remove a connection strategy by name.

        Args:
            strategy_name: Name of strategy to remove

        Example:
            >>> orchestrator.remove_strategy("hub_webrtc")
        """
        self.strategies = [s for s in self.strategies if s.name != strategy_name]
        logger.info("Removed strategy %s", strategy_name)
