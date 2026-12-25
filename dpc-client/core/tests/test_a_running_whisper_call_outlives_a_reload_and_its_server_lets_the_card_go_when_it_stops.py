"""One local Whisper alias, its audio.cpp server, its card lease and the provider objects that come and go
(ADR-052 S3b, section 3.1; ADR-058, the retirement amendment).

- The lease `whisper:<alias>:audio.cpp` is busy while a call runs, a warm grant after it, and is let go on every stop of
  the server: idle, release after a run, an unload asked for, a yield, the shutdown, a failed start. An alias on the CPU
  holds none.
- An unload never takes the server from under a call; the idle clock runs from the last call's end.
- A providers reload hands the running calls over: they are counted on the new object, a stale reference forwards to it,
  and an alias that is gone refuses. The server and its one lease stand through it.
- The shutdown waits for a running call, within one bound.

The server is a stand-in (`tests/_whisper_lease_helpers.py`); its lease, run gate, idle stop and yield are the real ones.
"""

import asyncio
import json
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from dpc_client_core.llm_manager import LLMManager
from dpc_client_core.managers import card_lease
from dpc_client_core.managers.card_lease import LeaseRefusedForPeer
from dpc_client_core.managers.llama_server_supervisor import serving_a_peer
from dpc_client_core.music.audiocpp import WHISPER_VRAM_MIB
from dpc_client_core.providers import whisper_provider as wp
from dpc_client_core.providers.whisper_provider import LocalWhisperProvider
from dpc_client_core.settings import Settings

from tests._card_lease_helpers import (  # noqa: F401
    BOUND, fast, hold_open, holding, music, nothing_left, until, waiting,
)
from tests._whisper_lease_helpers import _HEARINGS, Hearing, audiocpp_stand_in, gpu_whisper, lease_of, server_of

pytestmark = pytest.mark.usefixtures("fast")

HOLDER = "whisper:turbo:audio.cpp"


async def bounded(call):
    return await asyncio.wait_for(call, BOUND)


# -- the lease -----------------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_alias_on_the_cpu_holds_no_lease(monkeypatch):
    p = gpu_whisper(monkeypatch, device="cpu")
    assert (await bounded(p.transcribe("x", purpose="dictation")))["text"] == "x"
    assert card_lease.lease_named(HOLDER) is None and holding() == [] and p.is_model_loaded()


@pytest.mark.asyncio
async def test_a_call_holds_the_card_busy_while_it_runs_and_warm_after(monkeypatch):
    gate = asyncio.Event()
    p = gpu_whisper(monkeypatch, gate=gate)
    call = asyncio.create_task(p.transcribe("x", purpose="dictation", expected_s=4.0))
    await until(lambda: p.ran == ["x"])
    [row] = [r for r in wp_holders() if r["alias"] == HOLDER]
    assert row["busy"] is True and [use["what"] for use in row["uses"]] == ["dictation"]
    assert row["kind"] == "transcription" and row["vram_mib"] == WHISPER_VRAM_MIB
    assert row["eta_s"] is not None and 0 < row["eta_s"] <= 4.0
    gate.set()
    await bounded(call)
    assert lease_of(p).granted and holding() == [HOLDER], "a warm grant: the server is up, no use"
    assert wp_holders()[0]["busy"] is False
    await stop(p)


@pytest.mark.asyncio
async def test_two_calls_on_one_server_hold_the_card_one_after_another_and_an_unknown_or_outrun_one_is_unknown(monkeypatch):
    gate = asyncio.Event()
    p = gpu_whisper(monkeypatch, gate=gate)
    first = asyncio.create_task(p.transcribe("a", expected_s=30.0))
    await until(lambda: p.ran == ["a"])
    second = asyncio.create_task(p.transcribe("b", expected_s=20.0))
    server = server_of(p)
    await until(lambda: len(server._holding) == 2)
    assert 45.0 < wp_holders()[0]["eta_s"] <= 50.0, "the gate runs them in turn, so their times add up"
    server._holding[0][1] -= 31.0
    assert wp_holders()[0]["eta_s"] is None, "the first outran its estimate"
    server._holding[0][1] += 31.0
    third = asyncio.create_task(p.transcribe("c"))
    await until(lambda: len(server._holding) == 3)
    assert wp_holders()[0]["eta_s"] is None, "the third gave no estimate"
    gate.set()
    await bounded(asyncio.gather(first, second, third))
    assert server._holding == [] and wp_holders()[0]["eta_s"] is None
    await stop(p)


def wp_holders():
    from dpc_client_core.managers import llama_server_supervisor
    return llama_server_supervisor.card_holders()


async def stop(p):
    await bounded(p.shutdown_unload(timeout=2))
    await nothing_left()


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["idle", "release after the run", "unload", "yield", "shutdown"])
async def test_every_stop_of_the_server_lets_the_card_go(monkeypatch, how):
    p = gpu_whisper(monkeypatch, idle_s=0.05 if how == "idle" else 0)
    told = []
    monkeypatch.setattr(wp, "_unloaded_listener", lambda alias, model, reason: told.append((alias, model)))
    await bounded(p.transcribe("x", release_if_loaded_here=how == "release after the run"))
    if how == "unload":
        await bounded(p.unload_model_async("switched_provider"))
    elif how == "yield":
        assert await bounded(lease_of(p).give_up_for("qwen")) == "let_go"
    elif how == "shutdown":
        await bounded(p.shutdown_unload(timeout=2))
    await until(lambda: not lease_of(p).granted)
    assert p.unloads == 1 and holding() == [] and not p.is_model_loaded()
    assert told == [("turbo", wp.WHISPER_CHECKPOINT)], "the UI's warm mark goes, once"
    await nothing_left()


@pytest.mark.asyncio
async def test_a_server_that_did_not_start_lets_the_card_go(monkeypatch):
    p = gpu_whisper(monkeypatch, load_fails=True)
    with pytest.raises(RuntimeError, match="fake"):
        await bounded(p.transcribe("x"))
    await until(lambda: not lease_of(p).granted)
    assert holding() == []


@pytest.mark.asyncio
async def test_a_server_that_hears_a_call_refuses_a_yield_and_an_unload_and_idles_out_afterwards(monkeypatch):
    gate = asyncio.Event()
    p = gpu_whisper(monkeypatch, gate=gate, idle_s=0.1)
    call = asyncio.create_task(p.transcribe("x"))
    await until(lambda: p.ran == ["x"])
    assert await bounded(lease_of(p).give_up_for("qwen")) == "refused"
    await bounded(p.unload_model_async("requested"))
    await asyncio.sleep(0.3)   # past the idle seconds: a call that runs is no idleness
    assert p.unloads == 0 and p.is_model_loaded() and lease_of(p).granted
    gate.set()
    assert (await bounded(call))["text"] == "x"
    await until(lambda: p.unloads == 1 and not lease_of(p).granted)
    await nothing_left()


@pytest.mark.asyncio
async def test_zero_idle_seconds_never_stop_the_server(monkeypatch):
    p = gpu_whisper(monkeypatch, idle_s=0)
    await bounded(p.transcribe("x"))
    await asyncio.sleep(0.2)
    assert p.unloads == 0 and p.is_model_loaded()
    await stop(p)


@pytest.mark.asyncio
async def test_a_dictation_waiting_behind_music_starts_nothing_and_a_peer_is_refused_at_once(monkeypatch):
    """ADR-052, Confirmation test 24: each call takes its own place in the card's line, and nothing else is held."""
    job_over = asyncio.Event()
    yue2 = music()   # a running job, its ETA unknown (L10)
    job = asyncio.create_task(hold_open(yue2.lease, "music job J", job_over))
    await until(lambda: yue2.lease.granted)
    p = gpu_whisper(monkeypatch)
    dictation = asyncio.create_task(p.transcribe("d", purpose="dictation", wait_s=BOUND, expected_s=2.0))
    await until(lambda: waiting() == [HOLDER])
    assert p.loads == 0
    started = time.monotonic()
    with serving_a_peer("node-guest"):
        with pytest.raises(LeaseRefusedForPeer):
            await bounded(p.transcribe("peer", purpose="peer node-guest", expected_s=2.0))
    assert time.monotonic() - started < 0.5 and p.loads == 0
    click = asyncio.create_task(p.transcribe("t", purpose="music Transcribe", wait_s=None))
    await until(lambda: waiting() == [HOLDER, HOLDER])
    job_over.set()
    await bounded(job)
    assert [(await bounded(call))["text"] for call in (dictation, click)] == ["d", "t"]
    assert p.loads == 1
    await stop(p)


# -- the providers reload --------------------------------------------------------------------------------------------------


@pytest.fixture
def llm(tmp_path, monkeypatch):
    audiocpp_stand_in(monkeypatch)
    _HEARINGS["turbo"] = Hearing()
    config = {"providers": [{"alias": "turbo", "type": "local_whisper", "device": "cuda", "idle_unload_s": 0.1}],
              "voice_provider": "turbo"}
    path = tmp_path / "providers.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    manager = LLMManager(path)
    manager.test_config = config
    return manager


async def running(p, n=1):
    await until(lambda: p._active_transcriptions == n)


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["a config save", "the voice-provider switch"])
async def test_a_call_running_across_a_reload_counts_on_the_new_object_and_keeps_its_server(llm, how):
    hearing = _HEARINGS["turbo"]
    hearing.gate = asyncio.Event()
    old = llm.providers["turbo"]
    call = asyncio.create_task(old.transcribe("x"))
    await until(lambda: hearing.ran == ["x"])
    lease = lease_of(old)
    if how == "a config save":
        llm.save_config(llm.test_config)
    else:
        from dpc_client_core.voice_service import VoiceService
        with patch.object(VoiceService, "_load_voice_transcription_settings", lambda self: None):
            voice = VoiceService(llm_manager=llm, settings=MagicMock(),
                                 local_api=MagicMock(broadcast_event=AsyncMock()))
        assert (await voice.set_voice_provider("turbo"))["status"] == "success"
    new = llm.providers["turbo"]
    assert new is not old and old._successor is new
    assert (old._active_transcriptions, new._active_transcriptions) == (0, 1) and new.is_model_loaded()
    await bounded(new.unload_model_async("requested"))
    await asyncio.sleep(0.3)
    assert hearing.unloads == 0 and lease_of(new) is lease and lease.granted
    hearing.gate.set()
    assert (await bounded(call))["text"] == "x"
    assert new._active_transcriptions == 0 and new._drained.is_set()
    await until(lambda: hearing.unloads == 1)
    assert hearing.loads == 1 and not lease.granted


@pytest.mark.asyncio
async def test_a_stale_reference_forwards_its_call_and_its_ask_to_the_object_that_replaced_it(llm, monkeypatch):
    old = llm.providers["turbo"]
    llm.reload_providers()
    new = llm.providers["turbo"]
    seen = []
    real = LocalWhisperProvider._transcribe_on_audiocpp

    async def spy(self, slot, path, release, language, **kw):
        seen.append((self, language, kw["purpose"], kw["wait_s"], kw["expected_s"]))
        return await real(self, slot, path, release, language, **kw)

    monkeypatch.setattr(LocalWhisperProvider, "_transcribe_on_audiocpp", spy)
    assert (await bounded(old.transcribe("x", language="ru", purpose="dictation", wait_s=9.0, expected_s=3.0)))["text"] == "x"
    assert seen == [(new, "ru", "dictation", 9.0, 3.0)] and _HEARINGS["turbo"].languages == ["ru"]
    assert old._active_transcriptions == new._active_transcriptions == 0
    assert old.expected_seconds(30.0) == new.expected_seconds(30.0)
    await bounded(new.shutdown_unload(timeout=2))


@pytest.mark.asyncio
async def test_an_alias_a_reload_removed_refuses_and_its_server_goes(llm):
    old = llm.providers["turbo"]
    await bounded(old.transcribe("warm"))
    llm.config_path.write_text(json.dumps({"providers": []}), encoding="utf-8")
    llm.reload_providers()
    assert "turbo" not in llm.providers and old._successor is None
    for late in (old.transcribe("late"), old.ensure_model_loaded()):
        with pytest.raises(RuntimeError, match="removed or shut down"):
            await late
    await until(lambda: _HEARINGS["turbo"].unloads == 1 and not wp._AUDIOCPP_SLOTS)
    assert holding() == []


# -- the shutdown ------------------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_shutdown_lets_a_running_call_finish(monkeypatch):
    gate = asyncio.Event()
    p = gpu_whisper(monkeypatch, gate=gate)
    call = asyncio.create_task(p.transcribe("x"))
    await running(p)
    stopping = asyncio.create_task(p.shutdown_unload(timeout=3))
    await asyncio.sleep(0.1)
    assert not stopping.done() and p.unloads == 0 and not p._retired
    gate.set()
    assert (await bounded(call))["text"] == "x"
    await bounded(stopping)
    assert p.unloads == 1 and p._retired and holding() == []


@pytest.mark.asyncio
async def test_the_shutdown_stops_the_server_of_a_call_that_hangs_after_its_bound(monkeypatch, caplog):
    p = gpu_whisper(monkeypatch, gate=asyncio.Event())   # never set
    monkeypatch.setattr(wp, "_SHUTDOWN_DRAIN_FRACTION", 0.1)
    call = asyncio.create_task(p.transcribe("x"))
    await until(lambda: p.ran == ["x"])
    server = server_of(p)
    await bounded(p.shutdown_unload(timeout=2.0))
    assert not server.alive() and "still running after" in caplog.text
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call


# -- the setting ---------------------------------------------------------------------------------------------------------------


def test_the_idle_seconds_are_the_aliass_own_else_the_settings(monkeypatch, caplog):
    plain = LocalWhisperProvider("w", {"type": "local_whisper"})
    assert plain._idle_unload_s() == 0.0                                  # no source and no key: never
    monkeypatch.setattr(wp, "_idle_unload_source", lambda: 7)
    assert plain._idle_unload_s() == 7.0
    assert LocalWhisperProvider("w", {"type": "local_whisper", "idle_unload_s": "3"})._idle_unload_s() == 3.0
    assert LocalWhisperProvider("w", {"type": "local_whisper", "idle_unload_s": 0})._idle_unload_s() == 0.0
    assert LocalWhisperProvider("w", {"type": "local_whisper", "idle_unload_s": "soon"})._idle_unload_s() == 7.0
    assert "is not a number" in caplog.text


@pytest.mark.parametrize("raw,seconds", [(None, 300.0), ("0", 0.0), ("45", 45.0), ("nonsense", 300.0)])
def test_the_setting_defaults_to_300_and_reads_zero_as_never(tmp_path, raw, seconds):
    s = Settings(tmp_path)
    if raw is not None:
        s._config["local_transcription"]["idle_unload_s"] = raw
    assert s.get_local_transcription_idle_unload_s() == seconds
