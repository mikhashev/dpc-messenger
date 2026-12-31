"""Two nodes joined by a cable talk over the cable.

Seen on the Windows node, 2026-12-31 (team chat 593): the peer had a Wi-Fi and a
cable address, the one used last (Wi-Fi) was dialled first, and a dial to the cable
address left through a VPN whose route to the same subnet has the lower metric. A
107 MB file went at 0.6 MB/s beside an idle gigabit cable.

An address in the subnet of one of this node's interfaces is now dialled first, a
cable before Wi-Fi, when it answers; the dial is bound to that interface's own
address; and a large file first moves a connection that runs over something worse.
The operating system says which adapter is Wi-Fi, never its name (team chat 599).

The sockets here are loopback ones: 127.0.0.x stands for two interfaces. macOS has
127.0.0.1 only, so those tests are skipped there.
"""

import asyncio
import ctypes
import ipaddress
import socket
import ssl
import sys
import time
from functools import partial
from types import SimpleNamespace

import pytest

from dpc_client_core import own_addresses as own_addresses_module
from dpc_client_core import p2p_manager as p2p_module
from dpc_client_core.managers import file_transfer_manager as ftm
from dpc_client_core.managers.chunk_window import PeerLinkRates
from dpc_client_core.own_addresses import (
    LanInterface, OwnAddresses, answering_first, interface_toward, lan_interfaces,
)
from dpc_client_core.peer_cache import PeerCache, addresses_to_try
from tests.test_an_outbound_reconnect_closes_the_session_it_replaces import (
    _finish, _Identity, _manager, _Remote, _until,
)

PEER = "dpc-node-" + "d" * 32
needs_two_loopbacks = pytest.mark.skipif(sys.platform == "darwin", reason="macOS has 127.0.0.1 only")


def _interface(ip, network, wireless=False, speed=1000):
    return LanInterface(ip, ipaddress.IPv4Network(network), wireless, speed)


CABLE = _interface("10.20.0.1", "10.20.0.0/24")
WIFI = _interface("192.168.1.5", "192.168.1.0/24", wireless=True, speed=2400)


# --- which interfaces there are ----------------------------------------------------------


def _fake_psutil(monkeypatch, rows, down=()):
    """rows: name -> (ip, netmask, speed)."""
    fake = SimpleNamespace(
        net_if_addrs=lambda: {n: [SimpleNamespace(family=socket.AF_INET, address=ip, netmask=mask)]
                              for n, (ip, mask, _) in rows.items()},
        net_if_stats=lambda: {n: SimpleNamespace(isup=n not in down, speed=speed)
                              for n, (_, _, speed) in rows.items()},
    )
    monkeypatch.setitem(sys.modules, "psutil", fake)


@pytest.mark.parametrize("wifi, cable", [
    ("Wi-Fi", "Ethernet"), ("Sans fil", "wlan-looking cable"), ("\u65e0\u7ebf", "Ethernet 2"),
])
def test_a_cable_goes_before_a_wifi_whatever_the_two_are_called(monkeypatch, wifi, cable):
    _fake_psutil(monkeypatch, {wifi: ("192.168.1.5", "255.255.255.0", 2400),
                               cable: ("10.20.0.1", "255.255.255.0", 1000)})
    monkeypatch.setattr(own_addresses_module, "_is_wireless", lambda name: name == wifi)
    assert [(i.ip, i.wireless) for i in lan_interfaces()] == [("10.20.0.1", False), ("192.168.1.5", True)]


def test_linux_names_its_wireless_devices_in_sysfs(monkeypatch, tmp_path):
    for path in ("radio0/wireless", "radio1/phy80211", "wlan0"):
        (tmp_path / path).mkdir(parents=True)
    monkeypatch.setattr(own_addresses_module, "_SYS_CLASS_NET", tmp_path)
    told = {n: own_addresses_module._is_wireless(n, "linux") for n in ("radio0", "radio1", "wlan0", "gone")}
    assert told == {"radio0": True, "radio1": True, "wlan0": False, "gone": False}


@pytest.mark.parametrize("error, iftype, wireless", [(0, 71, True), (0, 6, False), (0, 53, False), (87, 71, False)])
def test_windows_gives_the_type_in_the_interface_luid(monkeypatch, error, iftype, wireless):
    def convert(name, luid):
        luid._obj.value = iftype << 48 | 5
        return error

    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(
        iphlpapi=SimpleNamespace(ConvertInterfaceAliasToLuid=convert)), raising=False)
    assert own_addresses_module._is_wireless("any", "win32") is wireless


def test_a_type_that_cannot_be_asked_for_is_not_wifi(monkeypatch):
    monkeypatch.setattr(ctypes, "windll", None, raising=False)
    assert own_addresses_module._is_wireless("Wi-Fi", "win32") is False


def test_a_vpn_an_unplugged_cable_and_a_useless_netmask_give_no_interface(monkeypatch):
    _fake_psutil(monkeypatch, {"AmneziaVPN": ("10.8.0.2", "255.255.255.0", 100000),
                               "Ethernet": ("10.20.0.1", "255.255.255.0", 1000),
                               "Ethernet 2": ("10.30.0.1", None, 1000),
                               "Ethernet 3": ("10.40.0.1", "0.0.0.0", 1000),
                               "Ethernet 4": ("10.50.0.1", "255.255.255.255", 1000),
                               "Wi-Fi": ("192.168.1.5", "255.255.255.0", 300)}, down=("Ethernet",))
    assert [i.ip for i in lan_interfaces()] == ["192.168.1.5"]


def test_interfaces_that_cannot_be_read_are_none_at_all(monkeypatch):
    monkeypatch.setattr(own_addresses_module, "_real_lan_addresses", lambda: 1 / 0)
    assert lan_interfaces() == []


@pytest.mark.parametrize("host, expected", [
    ("10.20.0.2", CABLE), ("192.168.1.9", WIFI),
    ("10.20.1.2", None),       # the neighbouring subnet
    ("10.20.0.1", None),       # our own address
    ("203.0.113.7", None), ("2001:db8::7", None), ("peer.example", None), ("", None), (None, None),
])
def test_the_interface_toward_a_host_is_the_one_in_its_subnet(host, expected):
    assert interface_toward(host, [WIFI, CABLE]) == expected


def test_of_a_cable_and_wifi_in_one_subnet_the_cable_is_taken():
    cable = _interface("192.168.1.6", "192.168.1.0/24")
    assert interface_toward("192.168.1.9", [WIFI, cable]) == cable


def test_the_smaller_subnet_is_taken_before_the_cable_as_a_route_table_does():
    wide = _interface("192.168.0.1", "192.168.0.0/16")
    assert interface_toward("192.168.1.9", [wide, WIFI]) == WIFI
    assert interface_toward("192.168.2.9", [wide, WIFI]) == wide


# --- the order ---------------------------------------------------------------------------


def _cached(tmp_path, *addresses, advertised=None):
    """A peer whose addresses worked in the order given: the last one most recently."""
    cache = PeerCache(tmp_path / "peer_cache.json")
    for ip in addresses:
        cache.add_or_update_peer(PEER, direct_ip=ip, direct_port=8888, direction="out")
    peer = cache.get_peer(PEER)
    for i, entry in enumerate(peer.addresses):
        entry["last_seen"] = f"2026-12-{10 + i}T00:00:00+00:00"
    if advertised:
        cache.set_local_addresses(PEER, advertised)
    return peer


@pytest.fixture
def order(monkeypatch):
    """The addresses as they are dialled, with these interfaces and these hosts answering."""
    async def ask(peer, interfaces, answering, own=None):
        async def answers(interface, host, port, timeout=0):
            return host in answering

        monkeypatch.setattr(own_addresses_module, "lan_interfaces", lambda: list(interfaces))
        monkeypatch.setattr(own_addresses_module, "answers_over", answers)
        return [e["ip"] for e in await answering_first(addresses_to_try(peer, own))]
    return ask


@pytest.mark.asyncio
async def test_the_cable_is_dialled_first_though_wifi_was_used_last(tmp_path, order):
    peer = _cached(tmp_path, "10.20.0.2", "203.0.113.7", "192.168.1.9")
    everyone = {"10.20.0.2", "192.168.1.9"}
    usual = ["192.168.1.9", "10.20.0.2", "203.0.113.7"]
    assert await order(peer, [CABLE, WIFI], everyone) == ["10.20.0.2", "192.168.1.9", "203.0.113.7"]
    # The neighbours: the cable is unplugged here, or there, or nobody answers at all.
    assert await order(peer, [WIFI], everyone) == usual
    assert await order(peer, [CABLE, WIFI], {"192.168.1.9"}) == usual
    assert await order(peer, [CABLE, WIFI], set()) == usual
    assert await order(peer, [], everyone) == usual


@pytest.mark.asyncio
async def test_a_cable_address_the_peer_only_told_us_goes_first(tmp_path, order):
    peer = _cached(tmp_path, "192.168.1.9", advertised=["172.16.5.5:8888", "10.20.0.2:8888"])
    assert await order(peer, [CABLE, WIFI], {"10.20.0.2", "192.168.1.9"}) == [
        "10.20.0.2", "192.168.1.9", "172.16.5.5"]


@pytest.mark.asyncio
async def test_an_address_that_is_our_own_is_not_moved_to_the_front(tmp_path, order):
    own = OwnAddresses()
    own.learn(CABLE.ip)
    peer = _cached(tmp_path, "192.168.1.9", CABLE.ip)
    assert await order(peer, [CABLE, WIFI], {"192.168.1.9", CABLE.ip}, own) == ["192.168.1.9", CABLE.ip]


@pytest.mark.asyncio
async def test_the_addresses_are_asked_together_and_a_public_one_is_not(monkeypatch):
    asked, all_asked = [], asyncio.Event()

    async def answers(interface, host, port, timeout=0):
        asked.append(host)
        if len(asked) == 2:
            all_asked.set()
        await asyncio.wait_for(all_asked.wait(), 5)  # one after the other would end here
        return True

    monkeypatch.setattr(own_addresses_module, "answers_over", answers)
    monkeypatch.setattr(own_addresses_module, "lan_interfaces", lambda: [CABLE, WIFI])
    entries = [{"ip": ip, "port": 8888} for ip in ("203.0.113.7", "192.168.1.9", "10.20.0.2")]
    assert [e["ip"] for e in await answering_first(entries)] == ["10.20.0.2", "192.168.1.9", "203.0.113.7"]
    monkeypatch.setattr(own_addresses_module, "lan_interfaces", lambda: 1 / 0)
    assert await answering_first(entries[:1]) == entries[:1]  # not even the interfaces are read


# --- the dial ----------------------------------------------------------------------------


def _seen_from(remote):
    """The address each connection to `remote` came from, TLS sessions only."""
    return [w.get_extra_info("peername")[0] for w in remote.writers]


def _patient(monkeypatch):
    """Loopback answers at once, but not within 1.5 s on a machine busy with something else
    (one failure in a full suite, 2026-12-31): these tests are not about that limit."""
    monkeypatch.setattr(own_addresses_module, "LAN_ANSWER_TIMEOUT_S", 10.0)
    monkeypatch.setattr(p2p_module, "answers_over",
                        partial(own_addresses_module.answers_over, timeout=10.0))


def _interfaces(monkeypatch, *interfaces):
    _patient(monkeypatch)
    for module in (p2p_module, own_addresses_module):
        monkeypatch.setattr(module, "lan_interfaces", lambda: list(interfaces))


@needs_two_loopbacks
@pytest.mark.asyncio
async def test_the_dial_leaves_by_the_interface_in_the_peers_subnet(tmp_path, monkeypatch):
    manager, _ = _manager(tmp_path)
    remote = _Remote(_Identity(), tmp_path, "remote")
    await remote.start()
    _interfaces(monkeypatch, _interface("127.0.0.2", "127.0.0.0/24"))
    try:
        await manager.connect_directly("127.0.0.1", remote.port, remote.identity.node_id, timeout=10)
        assert _seen_from(remote) == ["127.0.0.2"]
    finally:
        await _finish(manager, remote)


@pytest.mark.parametrize("interface", [
    None,                                                # no interface in the peer's subnet
    _interface("192.0.2.1", "127.0.0.0/24"),             # its address cannot be bound any more
])
@pytest.mark.asyncio
async def test_a_dial_with_no_usable_interface_goes_out_plainly(tmp_path, monkeypatch, interface):
    manager, _ = _manager(tmp_path)
    remote = _Remote(_Identity(), tmp_path, "remote")
    await remote.start()
    _interfaces(monkeypatch, *([interface] if interface else []))
    try:
        await manager.connect_directly("127.0.0.1", remote.port, remote.identity.node_id, timeout=10)
        assert _seen_from(remote) == ["127.0.0.1"]
    finally:
        await _finish(manager, remote)


@pytest.mark.asyncio
async def test_a_silent_interface_leaves_half_of_a_short_budget_for_the_plain_dial(monkeypatch):
    given = []

    async def silent(interface, host, port, timeout):
        given.append(timeout)
        return False

    monkeypatch.setattr(own_addresses_module, "lan_interfaces", lambda: [CABLE])
    monkeypatch.setattr(own_addresses_module, "answers_over", silent)
    for budget in (2.0, 60.0):
        assert await own_addresses_module.own_address_toward("10.20.0.2", 8888, budget) is None
    assert given == [1.0, own_addresses_module.LAN_ANSWER_TIMEOUT_S]


# --- the move before a large file --------------------------------------------------------


class _TwoWays:
    """One peer listening on `wifi` (127.0.0.1) and on `cable` (127.0.0.3)."""

    def __init__(self, tmp_path, monkeypatch):
        self.manager, _ = _manager(tmp_path)
        self.manager._interface_moves, self.manager._no_move_before = {}, {}
        identity = _Identity()
        self.wifi = _Remote(identity, tmp_path, "wifi")
        self.cable = _Remote(identity, tmp_path, "cable")
        self.target = identity.node_id
        self.interfaces = [_interface("127.0.0.2", "127.0.0.2/31"),
                           _interface("127.0.0.9", "127.0.0.0/31", wireless=True)]
        _patient(monkeypatch)
        for module in (p2p_module, own_addresses_module):
            monkeypatch.setattr(module, "lan_interfaces", lambda: list(self.interfaces))

    async def start(self, monkeypatch):
        await self.wifi.start()
        with monkeypatch.context() as m:
            m.setattr("tests.test_an_outbound_reconnect_closes_the_session_it_replaces.LOOPBACK", "127.0.0.3")
            await self.cable.start()
        await self.manager.connect_directly("127.0.0.1", self.wifi.port, self.target, timeout=10)
        self.manager.peer_cache.add_or_update_peer(
            self.target, direct_ip="127.0.0.3", direct_port=self.cable.port, direction="in")


@needs_two_loopbacks
@pytest.mark.asyncio
async def test_a_connection_over_wifi_moves_to_the_cable_once_and_stays_there(tmp_path, monkeypatch):
    way = _TwoWays(tmp_path, monkeypatch)
    await way.start(monkeypatch)
    try:
        old = way.manager.peers[way.target]
        # Two files at once: one move.
        moved = await asyncio.gather(way.manager.move_to_better_interface(way.target),
                                     way.manager.move_to_better_interface(way.target))
        assert sorted(moved) == [False, True]
        assert way.manager.peers[way.target] is not old and old.writer.is_closing()
        assert _seen_from(way.cable) == ["127.0.0.2"]
        await way.manager.send_message_to_peer(way.target, {"command": "FILE_CHUNK", "payload": {}})
        await _until(lambda: "FILE_CHUNK" in way.cable.sessions[0].received)
        assert await way.manager.move_to_better_interface(way.target) is False
        assert len(way.cable.sessions) == 1
    finally:
        await _finish(way.manager, way.wifi, way.cable)


@needs_two_loopbacks
@pytest.mark.asyncio
async def test_a_cable_that_does_not_answer_leaves_the_connection_and_is_not_asked_each_time(tmp_path, monkeypatch):
    way = _TwoWays(tmp_path, monkeypatch)
    await way.start(monkeypatch)
    asked = []

    async def no_answer(interface, host, port):
        asked.append(host)
        return False

    try:
        old = way.manager.peers[way.target]
        monkeypatch.setattr(p2p_module, "answers_over", no_answer)
        assert await way.manager.move_to_better_interface(way.target) is False
        assert await way.manager.move_to_better_interface(way.target) is False
        assert asked == ["127.0.0.3"]
        assert way.manager.peers[way.target] is old and not old.writer.is_closing()
        way.manager._no_move_before.clear()  # the minute is over
        assert await way.manager.move_to_better_interface(way.target) is False
        assert asked == ["127.0.0.3"] * 2
    finally:
        await _finish(way.manager, way.wifi, way.cable)


@needs_two_loopbacks
@pytest.mark.asyncio
async def test_with_the_cable_unplugged_or_no_connection_nothing_is_dialled(tmp_path, monkeypatch):
    way = _TwoWays(tmp_path, monkeypatch)
    await way.start(monkeypatch)
    try:
        way.interfaces = way.interfaces[1:]
        assert await way.manager.move_to_better_interface(way.target) is False
        assert await way.manager.move_to_better_interface(PEER) is False
        assert way.cable.sessions == []
    finally:
        await _finish(way.manager, way.wifi, way.cable)


@needs_two_loopbacks
@pytest.mark.asyncio
async def test_a_connection_already_on_the_cable_stays_though_the_peer_shows_its_wifi_address(tmp_path, monkeypatch):
    way = _TwoWays(tmp_path, monkeypatch)
    # The peer's Wi-Fi address, reached from our cable: what counts is where we leave from
    way.interfaces = [_interface("127.0.0.9", "127.0.0.0/31")]
    await way.start(monkeypatch)
    way.interfaces = [_interface("127.0.0.9", "127.0.0.2/31"),
                      _interface("127.0.0.1", "127.0.0.0/31", wireless=True)]
    try:
        assert await way.manager.move_to_better_interface(way.target) is False
        assert way.cable.sessions == []
    finally:
        await _finish(way.manager, way.wifi, way.cable)


# --- two nodes that dial each other at once ----------------------------------------------


async def _node(tmp_path, name):
    """A real manager that listens."""
    home = tmp_path / name
    home.mkdir()
    manager, _ = _manager(home)
    manager._interface_moves, manager._no_move_before = {}, {}
    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ctx.load_cert_chain(certfile=str(manager.cert_file), keyfile=str(manager.key_file))
    server = await asyncio.start_server(manager._handle_direct_connection, "127.0.0.1", 0, ssl=ctx)
    return manager, server, server.sockets[0].getsockname()[1]


async def _frames_pass(a, b):
    got = []

    async def received(node_id, message):
        got.append(message.get("command"))

    a.on_message_received = b.on_message_received = received
    await a.send_message_to_peer(b.node_id, {"command": "FROM_A", "payload": {}})
    await b.send_message_to_peer(a.node_id, {"command": "FROM_B", "payload": {}})
    await _until(lambda: {"FROM_A", "FROM_B"} <= set(got))


@pytest.mark.parametrize("first, gap", [(i, gap) for i in (0, 1) for gap in (0.0, 0.005, 0.01, 0.015, 0.02, 0.03, 0.06)])
@pytest.mark.asyncio
async def test_two_nodes_that_dial_each_other_keep_one_connection(tmp_path, first, gap):
    # The lower node id first, so that `first` says which of the two begins
    nodes = sorted([await _node(tmp_path, n) for n in ("a", "b")], key=lambda n: n[0].node_id)
    (a, _, _), (b, _, _) = nodes
    try:
        async def dial(i):
            if i != first:
                await asyncio.sleep(gap)
            other, _, port = nodes[1 - i]
            return await nodes[i][0].connect_directly("127.0.0.1", port, other.node_id, timeout=10)

        # A dial that was refused for the other's is no failure once that one is here
        results = await asyncio.gather(dial(0), dial(1), return_exceptions=True)
        assert not isinstance(results[0], Exception)

        def same_wire():
            at_a, at_b = a.peers.get(b.node_id), b.peers.get(a.node_id)
            return (at_a and at_b and at_a.writer.get_extra_info("sockname")
                    == at_b.writer.get_extra_info("peername"))

        await _until(same_wire)
        await asyncio.sleep(0.3)  # what is still closing closes
        assert same_wire()
        await _frames_pass(a, b)
    finally:
        for manager, server, _ in nodes:
            for peer in list(manager.peers.values()):
                await peer.close()
            server.close()


def _opened(direction, at, closing=False, kind="direct_tls"):
    return SimpleNamespace(direction=direction, opened_at=at, connection_type=kind,
                           writer=SimpleNamespace(is_closing=lambda: closing))


def _holding(own, old):
    manager = p2p_module.P2PManager.__new__(p2p_module.P2PManager)
    manager.node_id, manager.peers = own, {"n5": old} if old else {}
    return manager


@pytest.mark.parametrize("own, old, accepted_at, refused", [
    ("n1", _opened("out", 10), 10.1, True),
    ("n1", _opened("out", 10), 9.9, True),       # it came while our HELLO_ACK was on its way
    ("n9", _opened("out", 10), 10.1, False),     # the higher end refuses nobody
    ("n1", _opened("in", 10), 10.1, False),      # the peer dials again: its old one is dead
    ("n1", _opened("out", 10), 10 + p2p_module.CROSSED_DIALS_S, False),
    ("n1", _opened("out", 10, closing=True), 10.1, False),
    ("n1", _opened("out", 10, kind="webrtc"), 10.1, False),
    ("n1", None, 10.1, False),
])
def test_the_lower_end_refuses_a_dial_that_crossed_its_own(own, old, accepted_at, refused):
    assert _holding(own, old)._peers_dial_crossed_ours("n5", accepted_at) is refused


@pytest.mark.parametrize("own, old, dial_started, kept", [
    ("n9", _opened("in", 10), 9.9, True),
    ("n9", _opened("in", 10), 10.1, False),      # it was here before we dialled: we are moving off it
    ("n1", _opened("in", 10), 9.9, False),       # the lower end's own dial stands
    ("n9", _opened("in", 10, closing=True), 9.9, False),
    ("n9", _opened("out", 10), 9.9, False),
    ("n9", None, 9.9, False),
])
def test_the_higher_end_keeps_what_the_peer_opened_during_its_dial(own, old, dial_started, kept):
    assert _holding(own, old)._connection_given_meanwhile("n5", dial_started) is (old if kept else None)


@pytest.mark.parametrize("mover", [0, 1])
@pytest.mark.parametrize("wait", [False, True])
@pytest.mark.asyncio
async def test_a_second_dial_right_after_the_first_never_loses_both(tmp_path, mover, wait, monkeypatch):
    """The other end dials back at once (a move to the cable), or after the crossing time."""
    if wait:
        monkeypatch.setattr(p2p_module, "CROSSED_DIALS_S", 0.0)
    nodes = sorted([await _node(tmp_path, n) for n in ("a", "b")], key=lambda n: n[0].node_id)
    here, there = nodes[mover], nodes[1 - mover]
    try:
        await there[0].connect_directly("127.0.0.1", here[2], here[0].node_id, timeout=10)
        await _until(lambda: there[0].node_id in here[0].peers)
        await asyncio.sleep(0.1)
        first = here[0].peers[there[0].node_id]
        refused = mover == 1 and not wait
        try:
            await here[0].connect_directly("127.0.0.1", there[2], there[0].node_id, timeout=10)
            assert not refused
        except ConnectionError:
            assert refused
        await asyncio.sleep(0.3)
        assert (here[0].peers[there[0].node_id] is first) is refused
        await _frames_pass(here[0], there[0])
    finally:
        for manager, server, _ in nodes:
            for peer in list(manager.peers.values()):
                await peer.close()
            server.close()


@needs_two_loopbacks
@pytest.mark.asyncio
async def test_a_move_right_after_the_peers_dial_waits_until_it_will_not_be_refused(
        tmp_path, monkeypatch, caplog):
    caplog.set_level("DEBUG", logger="dpc_client_core")
    way = _TwoWays(tmp_path, monkeypatch)
    await way.start(monkeypatch)
    slept, real_sleep = [], asyncio.sleep

    async def sleep(seconds, *args):
        slept.append(seconds)
        await real_sleep(0)

    try:
        way.manager.peers[way.target].direction = "in"
        # Now, whatever the handshake took on a busy machine
        way.manager.peers[way.target].opened_at = time.monotonic()
        monkeypatch.setattr(p2p_module.asyncio, "sleep", sleep)
        # Failed once on an idle machine for a reason nobody saw: the log says which
        assert await way.manager.move_to_better_interface(way.target) is True, caplog.text
        monkeypatch.undo()
        assert any(p2p_module.CROSSED_DIALS_S - 1 < s <= p2p_module.CROSSED_DIALS_S + 0.5 for s in slept)
    finally:
        await _finish(way.manager, way.wifi, way.cable)


# --- the sender asks for it --------------------------------------------------------------


class _P2P:
    """A p2p manager with the data lane, as far as an offer needs one."""

    def __init__(self, moves=(), error=None):
        self.asked, self.moves, self.error = [], moves, error

    async def send_data_window(self, *args, **kwargs):
        raise AssertionError("not reached")

    async def move_to_better_interface(self, node_id):
        self.asked.append(node_id)
        if self.error:
            raise self.error
        return node_id in self.moves


OTHER = "dpc-node-" + "e" * 32


def _sender(p2p):
    manager = ftm.FileTransferManager.__new__(ftm.FileTransferManager)
    manager.p2p_manager, manager.link_rates = p2p, PeerLinkRates()
    for node_id in (PEER, OTHER):
        manager.link_rates.remember(node_id, "direct_tls", 600_000.0)
    return manager


@pytest.mark.asyncio
async def test_every_receiver_of_a_large_file_is_asked_about_and_a_small_file_asks_nobody():
    p2p = _P2P(moves={PEER})
    manager = _sender(p2p)
    await manager.take_better_interfaces(ftm.BETTER_INTERFACE_MIN_BYTES - 1, [PEER, OTHER])
    assert p2p.asked == []
    await manager.take_better_interfaces(ftm.BETTER_INTERFACE_MIN_BYTES, [PEER, OTHER])
    assert p2p.asked == [PEER, OTHER]
    # The rate of the link that is gone is forgotten, the other peer's is not.
    assert manager.link_rates.get(PEER, "direct_tls") is None
    assert manager.link_rates.get(OTHER, "direct_tls") == 600_000.0


@pytest.mark.asyncio
async def test_a_move_that_fails_does_not_stop_the_file():
    p2p = _P2P(error=OSError("no route"))
    manager = _sender(p2p)
    await manager.take_better_interfaces(ftm.BETTER_INTERFACE_MIN_BYTES, [PEER])
    assert p2p.asked == [PEER] and manager.link_rates.get(PEER, "direct_tls") == 600_000.0


@pytest.mark.parametrize("status, accepted", [
    (ftm.TransferStatus.PENDING, True), (ftm.TransferStatus.TRANSFERRING, False),
])
@pytest.mark.asyncio
async def test_a_chunk_asked_for_before_the_accept_came_is_the_accept(status, accepted):
    manager = _sender(_P2P())
    transfer = SimpleNamespace(node_id=PEER, direction="upload", status=status, total_chunks=3,
                               reconnect_wait=None, stream=object(), unsent_from=0, filename="a.zip", link=None)
    manager.active_transfers, manager._peer_of = {"t": transfer}, lambda node_id: None
    taken = []

    async def accept(node_id, transfer_id):
        taken.append((node_id, transfer_id))

    manager.handle_file_accept = accept
    await manager.handle_file_chunk_retry(PEER, {"transfer_id": "t", "chunk_index": 0})
    assert taken == ([(PEER, "t")] if accepted else [])


@pytest.mark.asyncio
async def test_a_burst_of_asks_before_the_stream_starts_sends_no_chunk_twice(monkeypatch):
    manager = _sender(_P2P())
    monkeypatch.setattr(ftm, "note_transfer", lambda *a, **k: None)
    transfer = SimpleNamespace(
        node_id=PEER, direction="upload", status=ftm.TransferStatus.PENDING, total_chunks=64,
        size_bytes=1, transfer_id="t", group_id=None, answer_timer=None, reconnect_wait=None,
        stream=None, unsent_from=None, filename="a.zip", link=None, window=None, resend_lock=None)
    manager.active_transfers = {"t": transfer}
    streams, resent = [], []

    async def broadcast(*args):
        await asyncio.sleep(0.05)

    async def stream(node_id, sent, first):
        streams.append(first)

    manager.local_api = SimpleNamespace(broadcast_event=broadcast)
    manager._stream_chunks = stream
    manager._read_chunk_frames = lambda sent, index, count: resent.append(index)
    await asyncio.gather(*(
        manager.handle_file_chunk_retry(PEER, {"transfer_id": "t", "chunk_index": i}) for i in range(64)))
    assert streams == [0] and resent == []


@pytest.mark.parametrize("given, steps", [(None, ["move", "size"]), (65536, [])])
@pytest.mark.asyncio
async def test_a_file_is_sized_after_the_move_and_a_size_the_caller_chose_moves_nothing(tmp_path, given, steps):
    class Sized(Exception):
        pass

    manager, done = _sender(_P2P()), []
    manager.active_transfers, manager.max_concurrent_transfers = {}, 3
    manager.verify_hash, manager.chunk_size = True, 65536

    async def move(size, node_ids):
        done.append("move")

    def size_for(size, node_ids):
        done.append("size")
        raise Sized

    async def fingerprint(*args, **kwargs):
        raise Sized

    manager.take_better_interfaces, manager.chunk_size_for = move, size_for
    manager.compute_file_fingerprint = fingerprint
    path = tmp_path / "a.zip"
    path.write_bytes(b"x")
    with pytest.raises(Sized):
        await manager.send_file(PEER, path, chunk_size=given)
    assert done == steps
