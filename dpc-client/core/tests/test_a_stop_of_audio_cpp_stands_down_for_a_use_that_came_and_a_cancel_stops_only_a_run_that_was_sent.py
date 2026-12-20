"""Review of 7bd84f43 (Anti, Zcode), the music side:

- **A stop that waits or unloads looks again.** The no-wait take that clears a warm audio.cpp for Whisper
  (`_music_audiocpp_off_the_card_for_whisper`) checks that nobody uses the server and then stops it; the stop takes the
  engine's lock and unloads for up to 10 s, and a use that came meanwhile keeps the server and its grant
  (`stop(..., only_if_idle=True)`, as the idle stop stands down). Inside a job's own use the stop is unchanged.
- **A cancel stops audio.cpp only when this call's request is at the server.** A cancel in the conversion of either
  request leaves a server that is running nothing of ours, and the work folder is gone either way (the server writes
  nothing into it: DPC writes the named outputs from the answer).

Server: `_fake_audiocpp_server.py`; Whisper is the stand-in of the sibling tests.
"""

import asyncio
import threading

import pytest

from dpc_client_core.music import audiocpp as ac
from dpc_client_core.music.library import MusicLibraryError

from tests._card_lease_helpers import BOUND, fast, nothing_left, until  # noqa: F401
from tests.test_align_auto_align_and_section_words_hear_on_audio_cpp_when_it_is_the_chosen_transcriber import (
    WORDS, _rig, _track_path,
)
from tests.test_lyrics_transcribe_uses_the_chosen_transcriber_on_the_separated_vocals import _leftovers


async def _use_that_stays(engine, release: asyncio.Event):
    """A job's use as the runner takes it: the lease's use and the engine's busy count."""
    async with engine.in_use("someone else's run", wait_s=BOUND):
        await release.wait()


async def _warm(svc, tid):
    """A take of the batch heard on audio.cpp: the server is left warm for GigaAM and separation."""
    path = await _track_path(svc, tid)
    assert await svc._music_words_on_audiocpp(path, purpose="music Auto-align", language="ru", wait_s=0.0)
    return path


# -- P1: a use that came while the stop unloaded or signalled ------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.usefixtures("fast")
async def test_a_use_that_comes_while_the_stop_unloads_keeps_the_server_and_its_grant(tmp_path, monkeypatch):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=WORDS)
    path = await _warm(svc, tid)
    release, task = asyncio.Event(), None
    real = engine.unload_all_models

    async def unload(**kw):
        nonlocal task
        task = asyncio.create_task(_use_that_stays(engine, release))
        await until(lambda: engine.card_lease._uses and engine.busy)    # the use is open before the unload answers
        return await real(**kw)
    monkeypatch.setattr(engine, "unload_all_models", unload)
    try:
        with pytest.raises(MusicLibraryError) as err:
            await svc._music_words_on_audiocpp(path, purpose="music Auto-align", language="de", wait_s=0.0)
        assert err.value.code == "card_busy"
        assert engine.alive() and engine.card_lease.granted and engine.card_lease._uses, "the new use keeps both"
        assert engine.state == "running"
    finally:
        release.set()
        if task is not None:
            await asyncio.wait_for(task, BOUND)
        await engine.shutdown()
    await nothing_left()


@pytest.mark.asyncio
@pytest.mark.usefixtures("fast")
async def test_a_use_that_comes_after_the_last_look_lets_the_stop_end_but_keeps_the_card(tmp_path, monkeypatch):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=WORDS)
    path = await _warm(svc, tid)
    release, task = asyncio.Event(), None
    real = engine._stop_proc

    async def stop_proc(proc, why):
        nonlocal task
        task = asyncio.create_task(_use_that_stays(engine, release))
        await until(lambda: engine.card_lease._uses and engine.busy)
        return await real(proc, why)
    monkeypatch.setattr(engine, "_stop_proc", stop_proc)
    try:
        assert await svc._music_words_on_audiocpp(path, purpose="music Auto-align", language="de", wait_s=0.0) is None
        assert not engine.alive(), "the child is gone, Whisper may load"
        assert engine.card_lease.granted, "the use that came meanwhile still holds the card (its next start asks again)"
    finally:
        release.set()
        if task is not None:
            await asyncio.wait_for(task, BOUND)
        await engine.shutdown()
    await nothing_left()


@pytest.mark.asyncio
@pytest.mark.usefixtures("fast")
async def test_a_no_wait_take_with_no_use_meanwhile_stops_the_server_and_lets_the_card_go(tmp_path, monkeypatch):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=WORDS)
    path = await _warm(svc, tid)
    try:
        assert await svc._music_words_on_audiocpp(path, purpose="music Auto-align", language="de", wait_s=0.0) is None
        assert not engine.alive() and not engine.card_lease.granted
    finally:
        await engine.shutdown()
    await nothing_left()


@pytest.mark.asyncio
@pytest.mark.usefixtures("fast")
@pytest.mark.parametrize("only_if_idle, stopped", [(True, False), (False, True)])
async def test_only_if_idle_stands_down_for_an_open_use_and_a_plain_stop_inside_a_jobs_use_does_not(
        tmp_path, monkeypatch, only_if_idle, stopped):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=WORDS)
    await _warm(svc, tid)
    release = asyncio.Event()
    task = asyncio.create_task(_use_that_stays(engine, release))
    try:
        await until(lambda: engine.card_lease._uses and engine.busy)
        assert await engine.stop("swap", keep_the_card=True, only_if_idle=only_if_idle) is stopped
        assert engine.alive() is not stopped and engine.card_lease.granted
    finally:
        release.set()
        await asyncio.wait_for(task, BOUND)
        await engine.shutdown()
    await nothing_left()


# -- P2: a cancel before the request is at the server --------------------------------------------------------------

def _slow_conversion(monkeypatch, which: int):
    """The `which`-th conversion of a run's input (1: the track, 2: the separated vocals) blocks until `go` is set."""
    real, calls = ac.decode_to_wav, []
    entered, go = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()

    def decode(*a, **kw):
        calls.append(a)
        if len(calls) == which:
            loop.call_soon_threadsafe(entered.set)
            assert go.wait(BOUND * 2)
        return real(*a, **kw)
    monkeypatch.setattr(ac, "decode_to_wav", decode)
    return entered, go


@pytest.mark.asyncio
@pytest.mark.usefixtures("fast")
@pytest.mark.parametrize("which", [1, 2])
async def test_a_cancel_in_the_conversion_of_either_request_leaves_a_warm_server_alone(tmp_path, monkeypatch, which):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=WORDS, whisper=False)
    path = await _track_path(svc, tid)
    await svc._music_transcribe_on_audiocpp("gigaam_asr", path, words=True)   # the server is warm, nobody uses it
    seen = []
    real = engine.stop

    async def stop(reason="ui_stop", **kw):
        seen.append(reason)
        return await real(reason, **kw)
    monkeypatch.setattr(engine, "stop", stop)
    entered, go = _slow_conversion(monkeypatch, which)
    call = asyncio.create_task(svc._music_transcribe_on_audiocpp("gigaam_asr", path, words=True))
    try:
        await asyncio.wait_for(entered.wait(), BOUND)
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        assert seen == [] and engine.alive() and engine.card_lease.granted and not engine.card_lease._uses
    finally:
        go.set()
        await engine.shutdown()
    await asyncio.sleep(0.1)    # the conversion thread ends and the folder the call made is gone
    assert _leftovers(tmp_path / "dpc") == []
    await nothing_left()


@pytest.mark.asyncio
@pytest.mark.usefixtures("fast")
async def test_a_cancel_after_a_request_was_answered_and_before_the_next_is_sent_stops_nothing_but_one_at_the_server_does(
        tmp_path, monkeypatch):
    """The first request (separation) answered and the second not yet sent: the server runs nothing. The neighbour
    in the same file's sibling tests: a cancel while the request runs stops it (`CANCEL_STOP`)."""
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=WORDS, whisper=False)
    path = await _track_path(svc, tid)
    seen = []
    real = engine.stop

    async def stop(reason="ui_stop", **kw):
        seen.append(reason)
        return await real(reason, **kw)
    monkeypatch.setattr(engine, "stop", stop)
    real_run, runs = engine.run_task, []

    async def run_task(model_id, request, **kw):
        runs.append(model_id)
        if len(runs) == 2:                       # the second request is asked for: the server must run nothing now
            raise asyncio.CancelledError()
        return await real_run(model_id, request, **kw)
    monkeypatch.setattr(engine, "run_task", run_task)
    try:
        with pytest.raises(asyncio.CancelledError):
            await svc._music_transcribe_on_audiocpp("gigaam_asr", path, words=True)
        assert runs == [ac.MEL_BAND_ROFORMER_MODEL_ID, "gigaam_asr"]
        assert seen == [] and engine.alive(), "the separation was answered; nothing of this call runs on the server"
    finally:
        await engine.shutdown()
    await nothing_left()
