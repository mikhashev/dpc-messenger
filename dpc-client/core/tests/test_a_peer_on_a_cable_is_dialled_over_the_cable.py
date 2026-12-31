"""Two nodes joined by a cable talk over the cable.

Seen on the Windows node, 2026-12-31 (team chat 593): the peer had a Wi-Fi and a
cable address, the one used last (Wi-Fi) was dialled first, and a dial to the cable
address left through a VPN whose route to the same subnet has the lower metric. A
107 MB file went at 0.6 MB/s beside an idle gigabit cable.

An address in the subnet of one of this node's interfaces is now dialled first, a
cable before Wi-Fi; the dial is bound to that interface's own address; and a large
file first moves a connection that runs over something worse.

The sockets here are loopback ones: 127.0.0.x stands for two interfaces. macOS has
127.0.0.1 only, so those tests are skipped there.
"""

import asyncio
import ipaddress
import socket
import sys
from types import SimpleNamespace

import pytest

from dpc_client_core import own_addresses as own_addresses_module
from dpc_client_core import p2p_manager as p2p_module
from dpc_client_core.managers import file_transfer_manager as ftm
from dpc_client_core.own_addresses import LanInterface, OwnAddresses, interface_toward, lan_interfaces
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
    ("Wi-Fi", "Ethernet"), ("WLAN", "Ethernet 2"), ("wlp3s0", "enp4s0"), ("wlan0", "eth0"),
    ("Wireless Network Connection", "Local Area Connection"),
])
def test_a_cable_goes_before_a_wifi_that_claims_a_higher_speed(monkeypatch, wifi, cable):
    _fake_psutil(monkeypatch, {wifi: ("192.168.1.5", "255.255.255.0", 2400),
                               cable: ("10.20.0.1", "255.255.255.0", 1000)})
    assert [(i.ip, i.wireless) for i in lan_interfaces()] == [("10.20.0.1", False), ("192.168.1.5", True)]


def test_a_vpn_an_unplugged_cable_and_a_missing_netmask_give_no_interface(monkeypatch):
    _fake_psutil(monkeypatch, {"AmneziaVPN": ("10.8.0.2", "255.255.255.0", 100000),
                               "Ethernet": ("10.20.0.1", "255.255.255.0", 1000),
                               "Ethernet 2": ("10.30.0.1", None, 1000),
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


def _order(peer, interfaces, own=None):
    return [e["ip"] for e in addresses_to_try(peer, own, interfaces)]


def test_the_cable_is_dialled_first_though_wifi_was_used_last(tmp_path):
    peer = _cached(tmp_path, "10.20.0.2", "203.0.113.7", "192.168.1.9")
    assert _order(peer, [CABLE, WIFI]) == ["10.20.0.2", "192.168.1.9", "203.0.113.7"]
    # The neighbour: the cable is unplugged here, and the old order is what is left.
    assert _order(peer, [WIFI]) == ["192.168.1.9", "10.20.0.2", "203.0.113.7"]
    assert _order(peer, []) == ["192.168.1.9", "10.20.0.2", "203.0.113.7"]


def test_a_cable_address_the_peer_only_told_us_goes_first_with_its_short_budget(tmp_path):
    peer = _cached(tmp_path, "192.168.1.9", advertised=["172.16.5.5:8888", "10.20.0.2:8888"])
    first, *rest = addresses_to_try(peer, None, [CABLE, WIFI])
    assert (first["ip"], bool(first.get("dial_timeout_s"))) == ("10.20.0.2", True)
    assert [e["ip"] for e in rest] == ["192.168.1.9", "172.16.5.5"]


def test_an_address_that_is_our_own_is_not_moved_to_the_front(tmp_path):
    own = OwnAddresses()
    own.learn(CABLE.ip)
    peer = _cached(tmp_path, "192.168.1.9", CABLE.ip)
    assert _order(peer, [CABLE, WIFI], own) == ["192.168.1.9", CABLE.ip]


# --- the dial ----------------------------------------------------------------------------


def _seen_from(remote):
    """The address each connection to `remote` came from, TLS sessions only."""
    return [w.get_extra_info("peername")[0] for w in remote.writers]


def _interfaces(monkeypatch, *interfaces):
    monkeypatch.setattr(p2p_module, "lan_interfaces", lambda: list(interfaces))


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
        monkeypatch.setattr(p2p_module, "lan_interfaces", lambda: list(self.interfaces))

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

    async def no_answer(host, port, timeout):
        asked.append(host)

    try:
        old = way.manager.peers[way.target]
        monkeypatch.setattr(way.manager, "own_address_toward", no_answer)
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


# --- the sender asks for it --------------------------------------------------------------


class _P2P:
    """A p2p manager with the data lane, as far as an accept needs one."""

    def __init__(self, during=None, error=None):
        self.asked, self.during, self.error = [], during, error

    async def send_data_window(self, *args, **kwargs):
        raise AssertionError("not reached")

    async def move_to_better_interface(self, node_id):
        self.asked.append(node_id)
        await asyncio.sleep(0)
        if self.during:
            self.during()
        if self.error:
            raise self.error


def _sender(p2p, size):
    """A FileTransferManager holding one offered upload, and the list of streams it starts."""
    manager = ftm.FileTransferManager.__new__(ftm.FileTransferManager)
    transfer = SimpleNamespace(
        node_id=PEER, direction="upload", status=ftm.TransferStatus.PENDING, size_bytes=size,
        filename="a.zip", group_id=None, total_chunks=1, answer_timer=None, transfer_id="t")
    streams = []

    async def stream(node_id, sent, first):
        streams.append((node_id, first))

    manager.p2p_manager, manager.local_api = p2p, None
    manager.active_transfers, manager._accepts_moving = {"t": transfer}, set()
    manager._stream_chunks = stream
    return manager, transfer, streams


@pytest.fixture(autouse=True)
def _no_transfer_notes(monkeypatch):
    monkeypatch.setattr(ftm, "note_transfer", lambda *a, **k: None)


@pytest.mark.parametrize("size, asked", [
    (ftm.BETTER_INTERFACE_MIN_BYTES - 1, []), (ftm.BETTER_INTERFACE_MIN_BYTES, [PEER]),
])
@pytest.mark.asyncio
async def test_a_large_file_looks_for_the_better_interface_and_a_small_one_does_not(size, asked):
    p2p = _P2P()
    manager, _, streams = _sender(p2p, size)
    await manager.handle_file_accept(PEER, "t")
    assert p2p.asked == asked and streams == [(PEER, 0)]


@pytest.mark.asyncio
async def test_a_file_is_sent_once_when_the_accept_comes_twice_and_also_when_the_move_fails():
    p2p = _P2P(error=OSError("no route"))
    manager, _, streams = _sender(p2p, ftm.BETTER_INTERFACE_MIN_BYTES)
    await asyncio.gather(manager.handle_file_accept(PEER, "t"), manager.handle_file_accept(PEER, "t"))
    assert p2p.asked == [PEER] and streams == [(PEER, 0)] and not manager._accepts_moving


@pytest.mark.asyncio
async def test_a_file_cancelled_during_the_move_is_not_sent():
    p2p = _P2P(during=lambda: manager.active_transfers.clear())
    manager, _, streams = _sender(p2p, ftm.BETTER_INTERFACE_MIN_BYTES)
    await manager.handle_file_accept(PEER, "t")
    assert streams == []
