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


# -- Anti's and Zcode's review of dd7b20ec and 1c43700e: a timeout in the cancel's tick, and a cancel during the stop --


import httpx  # noqa: E402

from dpc_client_core.music.runner import _Cancelled  # noqa: E402


class _Lease:
    def __init__(self):
        self.released = []

    def release_when_empty(self, why, holds=None):
        self.released.append((why, holds() if holds else None))


class _Engine:
    request_in_flight = False

    def __init__(self, gate=None, fails=False):
        self.stops, self.gate, self.fails, self.card_lease, self.up = [], gate, fails, _Lease(), True

    def alive(self):
        return self.up

    async def stop(self, why, keep_the_card=False):
        if self.gate is not None:
            await self.gate.wait()          # as a stop waiting for the engine's lock
        if self.fails:
            raise RuntimeError("the stop failed")
        self.stops.append((why, keep_the_card))
        self.up = False
        return True


def _timed_out_error():
    try:
        raise httpx.ReadTimeout("slow")
    except httpx.ReadTimeout as cause:
        err = MusicEngineError("engine_unreachable", "POST /v1/tasks/run gave up")
        err.__cause__ = cause
        return err


@pytest.mark.asyncio
@pytest.mark.parametrize("error, stopped", [
    (_timed_out_error, True),                                                 # the run goes on at the server
    (lambda: MusicEngineError("engine_refused", "POST /v1/tasks/run answered 400"), False),   # nothing runs there
])
async def test_a_request_that_ends_in_the_tick_of_the_cancel_is_stopped_when_it_timed_out(error, stopped):
    go, ended = asyncio.Event(), asyncio.Event()

    async def call():
        await go.wait()
        ended.set()
        raise error()

    async def check(job_id):
        go.set()                         # the request ends while the cancel is being read
        await ended.wait()
        await asyncio.sleep(0)
        raise _Cancelled()
    runner = _runner()
    runner._check = check
    runner._engine_call = functools.partial(MusicJobRunner._engine_call, runner)
    engine = _Engine()
    with pytest.raises(_Cancelled):
        await runner._engine_call("j1", engine, call())
    assert engine.stops == ([(ac.CANCEL_STOP, True)] if stopped else [])


@pytest.mark.asyncio
async def test_a_cancel_during_the_stop_does_not_cut_it_short_and_the_grant_goes_back_after_it():
    gate = asyncio.Event()
    engine = _Engine(gate)
    task = asyncio.ensure_future(ac.stop_shielded_from_a_cancel(engine, ac.CANCEL_STOP, keep_the_card=True,
                                                                what="a test"))
    await asyncio.sleep(0)
    task.cancel()                        # cancelled again while the stop waits for the lock
    with pytest.raises(asyncio.CancelledError):
        await task
    assert engine.stops == [] and engine.card_lease.released == []
    gate.set()
    await until(lambda: engine.stops)
    await asyncio.sleep(0)
    assert engine.stops == [(ac.CANCEL_STOP, True)]
    assert engine.card_lease.released and engine.card_lease.released[-1][1] is False      # no server: it goes back


@pytest.mark.asyncio
async def test_a_stop_with_no_cancel_is_awaited_and_a_failed_one_is_logged_not_raised(caplog):
    engine = _Engine()
    await ac.stop_shielded_from_a_cancel(engine, "swap", keep_the_card=False, what="a test")
    assert engine.stops == [("swap", False)]
    failing = _Engine(fails=True)
    await ac.stop_shielded_from_a_cancel(failing, ac.CANCEL_STOP, keep_the_card=True, what="a failing test")
    assert "stopping it after a failing test failed" in caplog.text
