"""A file's chunk size is picked by its size, its link and its owner, once, before it is hashed.

Every file used to go in 64 KB chunks, whatever its size: an 8.3 GB file was
127 099 FILE_CHUNK messages and moved at about 0.75 MB/s on the LAN (card
THE-SENDER-USES-ONE-64-KB-CHUNK-FOR-EVERY-FILE-SO-A-LARGE-FILE-COSTS-A-MESSAGE-PER-64-KB).
ADR-047 phase 0, accepted 2026-11-19 with Q2 decided by Mike as "scaled by file
size and by the link's measured speed": the sender picks the size per file,
the receiver already writes at index * the offer's chunk_size. The CRC list,
the offer and the send loop must all use the one size, so it is decided
before the fingerprint (managers/chunk_window.py).

Pure functions and the real FileTransferManager with a collecting wire;
nothing touches ~/.dpc; the same on every OS.
"""

import math
import zlib
from types import SimpleNamespace

import pytest

from dpc_client_core.managers import chunk_window as cw
from dpc_client_core.managers.chunk_window import (
    KiB, MiB, GiB, PeerLinkRates, choose_chunk_size, parse_chunk_size_setting,
)
from dpc_client_core.managers.file_transfer_manager import FileTransferManager
from tests._stand_in_files import put_stand_in

US = "dpc-node-" + "a" * 32
PEER = "dpc-node-" + "b" * 32
SLOW = "dpc-node-" + "c" * 32


# --- by file size: ADR-047's table ------------------------------------------------


@pytest.mark.parametrize("size, chunk", [
    (0, 64 * KiB),
    (1, 64 * KiB),
    (100 * MiB, 64 * KiB),          # the boundary is inclusive
    (100 * MiB + 1, 1 * MiB),
    (1 * GiB, 1 * MiB),
    (1 * GiB + 1, 4 * MiB),
    (47_039_860_096, 4 * MiB),      # the shard of 2026-10-20
])
def test_on_a_measured_fast_direct_link_the_size_follows_the_table(size, chunk):
    fast = 100e6  # a LAN rate: the rate cap is above every table entry
    assert choose_chunk_size(size, "direct_tls", fast) == chunk


def test_with_no_rate_measured_a_large_file_waits_at_one_mib():
    """The first large file to a peer: 1 MiB, the ADR's size, until a rate is known."""
    assert choose_chunk_size(8_329_503_582, "direct_tls", None) == 1 * MiB
    assert choose_chunk_size(500 * MiB, "direct_tls", None) == 1 * MiB
    assert choose_chunk_size(4 * MiB, "direct_tls", None) == 64 * KiB


# --- by tier ------------------------------------------------------------------------


@pytest.mark.parametrize("tier, chunk", [
    ("direct_tls", 4 * MiB),
    ("webrtc", 1 * MiB),
    ("udp_dtls", 64 * KiB),
    ("unknown", 64 * KiB),
    (None, 64 * KiB),
])
def test_the_connection_tier_caps_the_size(tier, chunk):
    assert choose_chunk_size(8 * GiB, tier, 100e6) == chunk


# --- by speed -----------------------------------------------------------------------


@pytest.mark.parametrize("rate, chunk", [
    (100e6, 4 * MiB),      # LAN
    (1.1e6, 128 * KiB),    # the VPN of 2026-10-28: 0.2 s holds 220 KB
    (0.75e6, 128 * KiB),   # the LAN figure of the same day
    (300e3, 32 * KiB),
    (50e3, 16 * KiB),      # tens of KB/s: never below the floor
    (5e3, 16 * KiB),
])
def test_a_slow_link_gets_a_smaller_chunk_so_one_frame_holds_it_about_the_slo(rate, chunk):
    got = choose_chunk_size(8 * GiB // 64, "direct_tls", rate)  # 128 MiB: the table says 1 MiB
    assert got == min(chunk, 1 * MiB)
    assert choose_chunk_size(4 * MiB, "direct_tls", rate) == min(chunk, 64 * KiB)
    if got > cw.MIN_CHUNK_BYTES:
        assert got / rate <= cw.CHAT_WAIT_SLO_S


def test_the_rate_cap_never_lengthens_the_crc_list_past_its_bound():
    size = 47_039_860_096
    chunk = choose_chunk_size(size, "direct_tls", 50e3)  # a crawl
    assert math.ceil(size / chunk) <= cw.MAX_CHUNKS_PER_OFFER


@pytest.mark.parametrize("tier", ["relay", "gossip", "udp_dtls", None, "webrtc", "direct_tls"])
def test_the_crc_floor_wins_over_the_tier_cap_with_or_without_a_pinned_size(tier):
    """The review of 9f8538f0: a pinned size was raised to the floor over the tier cap,
    but the adaptive size lost to it: 10 GiB through a relay went in 64 KiB chunks,
    163 840 CRCs, over the 2^17 bound. One rule on both paths: the floor wins (the
    receiver checks only the frame cap, so the bound is the sender's to keep)."""
    size = 10 * GiB
    for chunk in (choose_chunk_size(size, tier, None), choose_chunk_size(size, tier, 50e3),
                  choose_chunk_size(size, tier, None, pinned=1 * KiB)):
        assert chunk >= cw.crc_list_floor(size) == 128 * KiB
        assert math.ceil(size / chunk) <= cw.MAX_CHUNKS_PER_OFFER
    if tier not in ("webrtc", "direct_tls"):
        assert choose_chunk_size(size, tier, None) == 128 * KiB
        assert choose_chunk_size(size, tier, None, pinned=1 * KiB) == 128 * KiB
    assert choose_chunk_size(47_039_860_096, "relay", 100e6) == 512 * KiB
    assert choose_chunk_size(8 * GiB, "relay", None) == 64 * KiB  # at 2^17 entries exactly: the cap stands


def test_a_fan_out_through_a_relay_keeps_the_crc_floor(tmp_path):
    manager, _ = _manager(tmp_path, peers={
        PEER: SimpleNamespace(connection_type="relay"), SLOW: SimpleNamespace(connection_type="direct_tls")})
    assert manager.chunk_size_for(10 * GiB, [PEER, SLOW]) == 128 * KiB


# --- the owner's setting ------------------------------------------------------------


@pytest.mark.parametrize("raw, pinned", [
    ("auto", None), ("AUTO", None), ("", None), (None, None),
    ("65536", None),                 # the old default in every config.ini: no choice
    ("64KiB", 64 * KiB), ("1MiB", 1 * MiB), ("4 mib", 4 * MiB), ("2m", 2 * MiB),
    ("131072", 128 * KiB), ("65537", 65537),
    ("100", 1 * KiB),                # clamped up
    ("1024MiB", cw.MAX_CHUNK_BYTES),  # clamped down, a third of MAX_FRAME_BYTES once framed
    ("lots", None),
])
def test_the_setting_is_adaptive_unless_the_owner_wrote_a_size(raw, pinned):
    assert parse_chunk_size_setting(raw) == pinned


def test_a_pinned_size_wins_over_size_and_speed_on_a_direct_link():
    assert choose_chunk_size(8 * GiB, "direct_tls", 5e3, pinned=2 * MiB) == 2 * MiB
    assert choose_chunk_size(10, "direct_tls", None, pinned=16 * MiB) == 16 * MiB


@pytest.mark.parametrize("tier, chunk", [
    ("webrtc", 1 * MiB), ("relay", 64 * KiB), ("gossip", 64 * KiB), ("udp_dtls", 64 * KiB), (None, 64 * KiB),
])
def test_a_pinned_size_is_held_to_the_cap_of_any_tier_but_direct_tls(tier, chunk):
    """The review of 053157be: a pinned size bypassed the tier cap. The safer of its two
    options: the cap holds for a pinned size too, on every tier but direct TLS."""
    assert choose_chunk_size(500 * MiB, tier, 100e6, pinned=4 * MiB) == chunk
    assert choose_chunk_size(500 * MiB, tier, 100e6, pinned=16 * KiB) == 16 * KiB  # a smaller one stands


def test_a_pinned_size_never_makes_the_crc_list_longer_than_its_bound():
    """1 KiB over 6 GiB was 6.3 million CRCs, an offer above the 64 MiB frame cap: a
    ValueError at the offer. Raised at size selection instead."""
    size = 6 * GiB
    chunk = choose_chunk_size(size, "direct_tls", None, pinned=1 * KiB)
    assert chunk == 64 * KiB and math.ceil(size / chunk) <= cw.MAX_CHUNKS_PER_OFFER
    # The floor wins over the tier cap: the offer must fit whatever the link
    big = 47_039_860_096
    assert math.ceil(big / choose_chunk_size(big, "relay", None, pinned=1 * KiB)) <= cw.MAX_CHUNKS_PER_OFFER


def _manager(tmp_path, settings=None, peers=None):
    sent = []

    class _Wire:
        node_id = US

        async def send_message_to_peer(self, node_id, message):
            sent.append((node_id, message))

    wire = _Wire()
    wire.peers = peers or {}
    values = dict(settings or {})
    manager = FileTransferManager(
        p2p_manager=wire, firewall=SimpleNamespace(rules={}),
        settings=SimpleNamespace(get=lambda s, k, d=None: values.get(k, d)),
        local_api=None, storage_base_path=tmp_path,
    )
    return manager, sent


def test_the_manager_reads_the_old_default_as_adaptive_and_a_size_as_pinned(tmp_path, caplog):
    caplog.set_level("INFO", logger="dpc_client_core.managers.chunk_window")
    adaptive, _ = _manager(tmp_path, {"chunk_size": "65536"})
    assert adaptive.chunk_size_pinned is None and adaptive.chunk_size == 64 * KiB
    assert [r for r in caplog.records if "chunk_size = 65536" in r.getMessage() and "auto" in r.getMessage()]
    direct = {PEER: SimpleNamespace(connection_type="direct_tls")}
    pinned, _ = _manager(tmp_path, {"chunk_size": "1MiB"}, peers=direct)
    assert pinned.chunk_size_pinned == 1 * MiB
    assert pinned.chunk_size_for(10, [PEER]) == 1 * MiB
    assert pinned.chunk_size_for(6 * GiB, [PEER]) == 1 * MiB
    tiny, _ = _manager(tmp_path, {"chunk_size": "1KiB"}, peers=direct)
    assert tiny.chunk_size_for(6 * GiB, [PEER]) == 64 * KiB  # held to the CRC list's bound


def test_chunk_delay_is_zero_by_default(tmp_path):
    manager, _ = _manager(tmp_path)
    assert manager.chunk_delay == 0


@pytest.mark.parametrize("raw, delay", [
    ("0.001", 0.0),      # the old default in every older config.ini: no choice
    ("1e-3", 0.0),       # the same value written another way
    ("0", 0.0), ("", 0.0), (None, 0.0),
    ("0.002", 0.002), ("0.0011", 0.0011), ("0.5", 0.5),  # any other value is the owner's
    ("-1", 0.0), ("soon", 0.0), ("nan", 0.0),
])
def test_the_legacy_chunk_delay_reads_as_zero_and_any_other_is_honoured(raw, delay):
    assert cw.parse_chunk_delay_setting(raw) == delay


def test_the_manager_reads_the_legacy_chunk_delay_as_zero_and_says_so_once(tmp_path, caplog):
    caplog.set_level("INFO", logger="dpc_client_core.managers.chunk_window")
    legacy, _ = _manager(tmp_path, {"chunk_delay": "0.001"})
    assert legacy.chunk_delay == 0
    lines = [r for r in caplog.records if "chunk_delay = 0.001" in r.getMessage()]
    assert len(lines) == 1 and lines[0].levelname == "INFO"
    owner, _ = _manager(tmp_path, {"chunk_delay": "0.01"})
    assert owner.chunk_delay == 0.01


def test_a_fan_out_takes_the_smallest_size_any_member_would_get(tmp_path):
    peers = {PEER: SimpleNamespace(connection_type="direct_tls"),
             SLOW: SimpleNamespace(connection_type="direct_tls")}
    manager, _ = _manager(tmp_path, peers=peers)
    manager.link_rates.remember(PEER, "direct_tls", 100e6)
    manager.link_rates.remember(SLOW, "direct_tls", 300e3)
    assert manager.chunk_size_for(2 * GiB, [PEER]) == 4 * MiB
    assert manager.chunk_size_for(2 * GiB, [PEER, SLOW]) == 32 * KiB


def test_a_remembered_rate_is_forgotten_with_time_or_a_tier_change():
    now = [0.0]
    rates = PeerLinkRates(clock=lambda: now[0])
    rates.remember(PEER, "direct_tls", 1e6)
    assert rates.get(PEER, "direct_tls") == 1e6
    assert rates.get(PEER, "webrtc") is None
    now[0] = cw.LINK_RATE_MEMORY_S + 1
    assert rates.get(PEER, "direct_tls") is None


# --- one size for the CRCs, the offer and the loop ----------------------------------


@pytest.mark.asyncio
async def test_the_offer_carries_the_chosen_size_and_a_crc_list_cut_by_it(tmp_path):
    manager, sent = _manager(tmp_path, peers={PEER: SimpleNamespace(connection_type="direct_tls")})
    manager.link_rates.remember(PEER, "direct_tls", 100e6)
    path = tmp_path / "big.bin"
    size = 100 * MiB + 12345  # just over the first boundary: 1 MiB chunks
    put_stand_in(path, size)

    await manager.send_file(PEER, path)

    (offer,) = [m["payload"] for _, m in sent if m["command"] == "FILE_OFFER"]
    assert offer["chunk_size"] == 1 * MiB
    assert len(offer["chunk_hashes"]) == math.ceil(size / (1 * MiB)) == 101
    transfer = manager.active_transfers[offer["transfer_id"]]
    assert transfer.chunk_size == 1 * MiB and transfer.total_chunks == 101
    zero_mib = f"{zlib.crc32(bytes(1 * MiB)) & 0xffffffff:08x}"
    assert offer["chunk_hashes"][0] == zero_mib
    await manager.cancel_transfer(offer["transfer_id"])


@pytest.mark.asyncio
async def test_a_fan_outs_precomputed_pair_is_used_with_its_own_size(tmp_path):
    manager, sent = _manager(tmp_path, peers={PEER: SimpleNamespace(connection_type="direct_tls")})
    path = tmp_path / "f.bin"
    path.write_bytes(b"z" * (300 * KiB + 7))
    size = 128 * KiB
    file_hash, crcs = await manager.compute_file_fingerprint(path, chunk_size=size)
    assert len(crcs) == 3

    await manager.send_file(PEER, path, file_hash=file_hash, chunk_hashes=crcs, chunk_size=size)

    (offer,) = [m["payload"] for _, m in sent if m["command"] == "FILE_OFFER"]
    assert offer["chunk_size"] == size and offer["chunk_hashes"] == crcs
    await manager.cancel_transfer(offer["transfer_id"])


@pytest.mark.asyncio
async def test_a_pair_hashed_at_another_size_is_hashed_again_not_offered_wrong(tmp_path):
    manager, sent = _manager(tmp_path, peers={PEER: SimpleNamespace(connection_type="direct_tls")})
    path = tmp_path / "f.bin"
    path.write_bytes(b"z" * (300 * KiB + 7))
    file_hash, crcs = await manager.compute_file_fingerprint(path, chunk_size=128 * KiB)

    await manager.send_file(PEER, path, file_hash=file_hash, chunk_hashes=crcs, chunk_size=64 * KiB)

    (offer,) = [m["payload"] for _, m in sent if m["command"] == "FILE_OFFER"]
    assert offer["chunk_size"] == 64 * KiB and len(offer["chunk_hashes"]) == 5
    await manager.cancel_transfer(offer["transfer_id"])
