"""ADR-052 S3 follow-up 7: what the group-chat reviews #58 and #61 (Ark), #59 (Johnny) and #60 (Forge)
found in S3d (`c4590d19`) and the commits after it.

**The twin checks the RAM in its own load** (Ark #61-3, the S3d note's "[unverified] ... not guarded"):
a twin seen warm at L12's seam and unloaded by its idle timer before the call loads cold; the check now
runs where the load runs, so the snapshot at the seam is no longer the only one.

**The INFO line says what L12 compared** (Ark #58-2, #58-3; Johnny #59-1, #59-2): behind a local engine
that stays on the card, the GPU's wait is not estimated (item 1a), so the line says "not compared"
rather than reading as a measurement; a contention factor of 1 says it applied no penalty.

**`let_peers_use_cpu_twin: 1`** (Ark #61-6): a JSON 1 turns it on, as the string "1" did.

**The agent tool's `queue_wait_s` default is the seed table's** (Johnny #59): one value in two
carriers, held by a comment until now.

Real supervisors faked at their seams, a real Whisper provider and its real twin over stand-ins for their
audio.cpp servers, as in tests 30-33; no model.
"""

import asyncio
import logging

import pytest

from dpc_client_core.dpc_agent.tools import transcribe as transcribe_tool
from dpc_client_core.providers import whisper_provider as wp
from dpc_client_core.providers.whisper_provider import (
    LocalWhisperProvider, RoutedToCpu, TwinDidNotLoad, transcribe_with_route)
from dpc_client_core.settings import _SEEDED_KEYS

from tests._card_lease_helpers import BOUND, fast, nothing_left, until  # noqa: F401
from tests._whisper_lease_helpers import cpu_twin, gpu_whisper, host_ram, l12_settings
from tests.test_a_busy_strata_lets_short_files_on_the_cpu_with_the_contention_factor import a_turn_on, ask
from tests.test_music_swaps_out_an_idle_supervisor_when_nothing_waits import quick, running_strata  # noqa: F401
from tests.test_one_local_engine_holds_the_card import card  # noqa: F401

NEEDED = wp._TWIN_RAM_MIB + wp._RAM_MARGIN_MIB


# --- Ark #61-3: the twin checks the RAM where it loads -----------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("available, words", [(NEEDED - 1, f"{NEEDED} MiB needed"), (None, "could not be read")])
async def test_a_twin_that_starts_cold_checks_the_ram_there(monkeypatch, available, words):
    twin = cpu_twin(monkeypatch, gpu_whisper(monkeypatch))
    host_ram(monkeypatch, available)
    with pytest.raises(TwinDidNotLoad, match=words):
        await asyncio.wait_for(twin.transcribe("f.wav", audio_s=30.0), BOUND)
    assert twin.loads == 0 and not twin.is_model_loaded()


@pytest.mark.asyncio
async def test_with_the_ram_it_needs_or_warm_the_twin_runs(monkeypatch):
    twin = cpu_twin(monkeypatch, gpu_whisper(monkeypatch))
    host_ram(monkeypatch, NEEDED)
    await asyncio.wait_for(twin.transcribe("f.wav", audio_s=30.0), BOUND)
    host_ram(monkeypatch, 100)   # its own memory is taken already
    assert (await asyncio.wait_for(twin.transcribe("g.wav", audio_s=30.0), BOUND))["text"] == "cpu g.wav"
    assert twin.loads == 1
    await twin.shutdown_unload(timeout=2)


@pytest.mark.asyncio
async def test_a_twin_unloaded_after_the_seam_is_refused_inside_its_own_turn(monkeypatch):
    """L12 saw the twin warm (no RAM check at the seam); its idle stop came before the call; the start's
    own check refuses, and section 3.5 turns the twin's failure into the refusal."""
    twin = cpu_twin(monkeypatch, gpu_whisper(monkeypatch))
    host_ram(monkeypatch, 1000)

    class Seam:
        async def transcribe(self, audio_path, **kw):
            raise RoutedToCpu(twin, {"route": "cpu"}, if_it_fails=lambda reason: PermissionError(reason))

    with pytest.raises(PermissionError, match=f"1000 MiB of host RAM available, {NEEDED} MiB needed"):
        await asyncio.wait_for(transcribe_with_route(Seam(), "f.wav", audio_s=30.0), BOUND)
    assert not twin.is_model_loaded()


# --- Ark #58-2, #58-3, Johnny #59-1, #59-2: the INFO line says what was compared ---------------------


@pytest.mark.usefixtures("fast", "quick")
class TestTheLineSaysWhatL12Compared:
    @pytest.mark.asyncio
    async def test_behind_an_engine_that_stays_the_gpu_is_not_compared(self, tmp_path, monkeypatch, caplog):
        host_ram(monkeypatch, 64_000)
        await running_strata(tmp_path)
        p = gpu_whisper(monkeypatch)
        cpu_twin(monkeypatch, p)
        over, turn = await a_turn_on("flash")
        with caplog.at_level(logging.INFO, logger=wp.logger.name):
            result = await asyncio.wait_for(transcribe_with_route(p, "f", **ask(p, 120.0)), BOUND)
        assert result["device"] == "cpu"
        route = p.last_route
        assert route["gpu_s"] is None and route["gpu_compared"] is False
        assert "not compared" in route["why"] and "behind a local engine" in route["why"]
        assert "long (unknown)" not in route["why"], "a rule, not a measurement"
        assert any("not compared" in r.getMessage() for r in caplog.records)
        over.set()
        await asyncio.wait_for(turn, BOUND)
        await nothing_left()

    @pytest.mark.asyncio
    async def test_a_factor_of_one_says_it_applied_no_penalty(self, tmp_path, monkeypatch):
        host_ram(monkeypatch, 64_000)
        l12_settings(monkeypatch, cpu_contention_factor=1.0)
        await running_strata(tmp_path)
        p = gpu_whisper(monkeypatch)
        cpu_twin(monkeypatch, p)
        over, turn = await a_turn_on("flash")
        await asyncio.wait_for(transcribe_with_route(p, "f", **ask(p, 60.0)), BOUND)
        why = p.last_route["why"]
        assert "a busy Strata" in why and "cpu_contention_factor 1, no penalty" in why
        assert "x1 for a busy Strata" not in why
        over.set()
        await asyncio.wait_for(turn, BOUND)
        await nothing_left()


# --- Ark #61-6: a JSON 1 turns the peer setting on ---------------------------------------------------


@pytest.mark.parametrize("value, on", [(True, True), (1, True), ("1", True), ("true", True),
                                       (False, False), (0, False), (2, False), (1.0, False), (None, False)])
def test_let_peers_use_cpu_twin_reads_a_json_one(value, on):
    p = LocalWhisperProvider("w", {"type": "local_whisper"})
    p.config["let_peers_use_cpu_twin"] = value
    assert p._lets_peers_use_the_twin() is on


# --- Johnny #59: one queue_wait_s default ------------------------------------------------------------


def test_the_agent_tools_queue_wait_default_is_the_seed_tables():
    assert transcribe_tool._DEFAULT_QUEUE_WAIT_S == float(_SEEDED_KEYS[("local_transcription", "queue_wait_s")][0])
