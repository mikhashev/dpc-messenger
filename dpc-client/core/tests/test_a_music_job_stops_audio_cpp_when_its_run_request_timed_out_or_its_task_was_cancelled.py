"""Anti's review (team chat 1031), P1: the runner's `_engine_call` stopped the audio.cpp server only for the person's
cancel read between polls. A `/v1/tasks/run` request that timed out (the run goes on at the server) and a cancel of
the job's task itself (`CancelledError`, not an `Exception`) left the abandoned run holding the card and the grant.
Both stop it now with `CANCEL_STOP`, the job's own grant kept; a refusal and a cancel before the request went out
leave the server alone.

Server: `_fake_audiocpp_server.py`, as the sibling tests of `_music_transcribe_on_audiocpp`.
"""

import asyncio
import functools
import types

import pytest

from dpc_client_core.music import audiocpp as ac
from dpc_client_core.music.engine_base import MusicEngineError
from dpc_client_core.music.runner import MusicJobRunner

from tests._card_lease_helpers import BOUND, fast, nothing_left, until  # noqa: F401
from tests.test_a_start_waits_for_a_stop_under_way_a_timed_out_music_run_is_stopped_and_a_path_is_cut_in_every_spelling import (
    _timing_out,
)
from tests.test_lyrics_transcribe_uses_the_chosen_transcriber_on_the_separated_vocals import _runs


def _runner():
    """The two methods under test on a stand-in with the runner's `engine_poll_s` and a `_check` that never cancels."""
    async def check(job_id):
        return None
    ns = types.SimpleNamespace(engine_poll_s=0.02, _check=check)
    ns._stop_after_abandoned_run = functools.partial(MusicJobRunner._stop_after_abandoned_run, ns)
    ns._engine_call = functools.partial(MusicJobRunner._engine_call, ns)
    return ns


async def _up(engine):
    await engine.start(models=[engine.gigaam_asr_registration(engine.gigaam_asr_precision())])


@pytest.mark.asyncio
@pytest.mark.usefixtures("fast")
async def test_a_run_request_that_timed_out_stops_the_server_and_keeps_the_jobs_grant(tmp_path, monkeypatch):
    svc, tid, record, engine, seen = await _timing_out(
        tmp_path, monkeypatch, modes="gigaam_words,slow_run", slow_model=ac.GIGAAM_ASR_MODEL_ID)
    kept = []
    real = engine.stop

    async def stop(reason="ui_stop", **kw):
        kept.append(kw.get("keep_the_card"))
        return await real(reason, **kw)
    monkeypatch.setattr(engine, "stop", stop)
    try:
        async with engine.in_use("music job j1", wait_s=BOUND):
            await _up(engine)
            with pytest.raises(MusicEngineError) as err:
                await _runner()._engine_call("j1", engine, engine.run_task(
                    ac.GIGAAM_ASR_MODEL_ID, {"return_timestamps": True}, timeout_s=0.5))
            assert ac._timed_out(err.value)
            assert seen == [ac.CANCEL_STOP] and kept == [True] and not engine.alive()
            assert engine.card_lease.granted, "the job's own use still holds its grant"
    finally:
        await engine.shutdown()
    await nothing_left()


@pytest.mark.asyncio
@pytest.mark.usefixtures("fast")
async def test_a_run_request_the_server_refused_leaves_it_running(tmp_path, monkeypatch):
    svc, tid, record, engine, seen = await _timing_out(tmp_path, monkeypatch, modes="gigaam_words,fail_run")
    try:
        async with engine.in_use("music job j1", wait_s=BOUND):
            await _up(engine)
            with pytest.raises(MusicEngineError) as err:
                await _runner()._engine_call("j1", engine, engine.run_task(ac.GIGAAM_ASR_MODEL_ID, {}))
            assert not ac._timed_out(err.value)
            assert seen == [] and engine.alive()
    finally:
        await engine.shutdown()
    await nothing_left()


@pytest.mark.asyncio
@pytest.mark.usefixtures("fast")
async def test_a_cancelled_task_stops_the_run_it_sent(tmp_path, monkeypatch):
    svc, tid, record, engine, seen = await _timing_out(tmp_path, monkeypatch, modes="gigaam_words,slow_run")
    monkeypatch.setattr(engine, "_load_timeout_s", lambda model_id: 30.0)
    try:
        async with engine.in_use("music job j1", wait_s=BOUND):
            await _up(engine)
            task = asyncio.create_task(_runner()._engine_call("j1", engine, engine.run_task(
                ac.GIGAAM_ASR_MODEL_ID, {}, timeout_s=30.0)))
            await until(lambda: _runs(record) and engine.request_in_flight)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 30)
            assert seen == [ac.CANCEL_STOP] and not engine.alive() and not engine.request_in_flight
    finally:
        await engine.shutdown()
    await nothing_left()


@pytest.mark.asyncio
@pytest.mark.usefixtures("fast")
async def test_a_cancelled_task_whose_request_had_not_gone_out_stops_nothing(tmp_path, monkeypatch):
    """The neighbour: a call that has sent nothing (still in its conversion, here a sleep) left nothing at the server."""
    svc, tid, record, engine, seen = await _timing_out(tmp_path, monkeypatch, modes="gigaam_words")
    try:
        async with engine.in_use("music job j1", wait_s=BOUND):
            await _up(engine)
            task = asyncio.create_task(_runner()._engine_call("j1", engine, asyncio.sleep(30)))
            await asyncio.sleep(0.1)
            assert not engine.request_in_flight
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 30)
            assert seen == [] and engine.alive()
    finally:
        await engine.shutdown()
    await nothing_left()
