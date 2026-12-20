"""Anti's review (team chat 1031), P2: the describer on audio.cpp stopped a cancelled or timed-out request after it had
left `in_use()`, as the transcriber does inside it; a contender waiting in the lease line could be granted the card while
the server was still running the abandoned run. The stop is inside the use now; a refusal leaves the server alone. And
`_music_describe_audiocpp_refuse` takes no audio.cpp (None)."""

import asyncio

import pytest

from dpc_client_core.music import audiocpp as ac
from dpc_client_core.music import describe

from tests._card_lease_helpers import BOUND, fast, nothing_left, until  # noqa: F401
from tests.test_the_describer_runs_music_flamingo_on_audio_cpp_when_describe_alias_says_audiocpp import (
    TRACK, _runs, _setup,
)


def _watch_stops(engine, monkeypatch):
    seen = []
    real = engine.stop

    async def stop(reason="ui_stop", **kw):
        seen.append((reason, bool(engine.card_lease._uses), kw.get("keep_the_card")))
        return await real(reason, **kw)
    monkeypatch.setattr(engine, "stop", stop)
    return seen


@pytest.mark.asyncio
@pytest.mark.usefixtures("fast")
async def test_a_cancelled_describe_stops_the_server_while_its_use_of_the_card_is_open(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_AUDIOCPP_SLOW_S", "30")
    service, engine, record, ffmpeg, decoded = _setup(tmp_path, monkeypatch, modes="slow_run")
    seen = _watch_stops(engine, monkeypatch)
    task = asyncio.create_task(service.describe_music_track(track_id=TRACK))
    try:
        await until(lambda: _runs(record))                  # the request is at the server
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 30)
        assert seen == [(ac.CANCEL_STOP, True, True)], "the stop came before the use ended, the grant kept for its return"
        assert not engine.alive() and not engine.card_lease.granted and not engine.card_lease._uses
    finally:
        await engine.shutdown()
    await nothing_left()


@pytest.mark.asyncio
@pytest.mark.usefixtures("fast")
async def test_a_describe_the_server_refused_leaves_it_running(tmp_path, monkeypatch):
    service, engine, record, ffmpeg, decoded = _setup(tmp_path, monkeypatch, modes="fail_run")
    seen = _watch_stops(engine, monkeypatch)
    try:
        out = await service.describe_music_track(track_id=TRACK)
        assert out["status"] == "error"
        assert seen == [] and engine.alive()
    finally:
        await engine.shutdown()
    await nothing_left()


def test_remembering_a_refusal_without_audio_cpp_is_a_no_op(tmp_path, monkeypatch):
    service, engine, *_ = _setup(tmp_path, monkeypatch)
    service._music_describe_audiocpp_refuse(None, "the package is not the pinned file")
    assert "_music_describe_audiocpp_refused" not in service.__dict__
    # the neighbour: with the engine it is remembered
    service._music_describe_audiocpp_refuse(engine, "the package is not the pinned file.")
    assert service.__dict__["_music_describe_audiocpp_refused"][0] == "the package is not the pinned file"
