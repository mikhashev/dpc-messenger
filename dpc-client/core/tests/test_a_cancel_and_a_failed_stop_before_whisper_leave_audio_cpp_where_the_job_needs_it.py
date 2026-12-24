"""Review of 89691f34 (Anti, Zcode): the stops of audio.cpp around a Whisper fallback hold in every order the job
unwinds in, never evict a generator, never swallow a stop that did not take, and a Whisper-chosen Align reads no lyrics
for GigaAM. Server: `_fake_audiocpp_server.py`; Whisper is the stand-in of the sibling tests."""

import asyncio

import pytest

from dpc_client_core.managers import card_lease
from dpc_client_core.music import audiocpp as ac
from dpc_client_core.music.library import MusicLibraryError

from tests._card_lease_helpers import BOUND, fast, hold_open, music, nothing_left, until  # noqa: F401
from tests.test_align_auto_align_and_section_words_hear_on_audio_cpp_when_it_is_the_chosen_transcriber import (
    RU, WORDS, _rig, _track_path,
)


def _record_stops(engine, monkeypatch, *, fail=None):
    """Every `stop` the engine gets, as (reason, keep_the_card). `fail()` (when it says so) makes one not take: it
    raises or just answers False, and the server stays."""
    seen = []
    real = engine.stop

    async def stop(reason="ui_stop", **kw):
        seen.append((reason, kw.get("keep_the_card", False)))
        outcome = fail() if fail is not None else None
        if outcome == "raise":
            raise RuntimeError("stand-in: the stop failed")
        if outcome == "stay":
            return False
        return await real(reason, **kw)
    monkeypatch.setattr(engine, "stop", stop)
    return seen


def _hang_on_the_run(engine, monkeypatch):
    """The first run on the server never answers; `started` is set when it begins."""
    started = asyncio.Event()

    async def run_task(*a, **kw):
        kw["on_sent"]()   # the request is at the server
        started.set()
        await asyncio.Event().wait()
    monkeypatch.setattr(engine, "run_task", run_task)
    return started


async def _the_job(engine, svc, path, box, started):
    """What `runner._align_in_the_jobs_use` does: the job's use, `ask_beside`, the align as a task of its own that a
    cancel of the job cancels in turn."""
    async with engine.in_use("music job J", wait_s=BOUND):
        with card_lease.ask_beside(engine.card_lease):
            task = asyncio.get_running_loop().create_task(svc._music_transcribe_for_align(path))
            box["task"] = task
            try:
                await asyncio.wait([task])
            except asyncio.CancelledError:
                task.cancel()
                raise


# -- P1-1: a cancel stops audio.cpp whether the job's own use is still open or already closed -----------------------

@pytest.mark.asyncio
@pytest.mark.usefixtures("fast")
@pytest.mark.parametrize("cancel, stops", [
    ("the job", [(ac.CANCEL_STOP, False)]),    # the job unwinds first: its use is closed before the task's finally
    ("the align", [(ac.CANCEL_STOP, True)]),   # the task alone: the job's use is still open, its grant stays
])
async def test_a_cancel_stops_audio_cpp_with_the_jobs_use_closed_or_still_open(tmp_path, monkeypatch, cancel, stops):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=WORDS, whisper=False)
    seen = _record_stops(engine, monkeypatch)
    started = _hang_on_the_run(engine, monkeypatch)
    box = {}
    job = asyncio.create_task(_the_job(engine, svc, await _track_path(svc, tid), box, started))
    try:
        await asyncio.wait_for(started.wait(), BOUND)
        (job if cancel == "the job" else box["task"]).cancel()
        await asyncio.gather(job, return_exceptions=True)
        await until(lambda: box["task"].done())
        assert seen == stops and not engine.alive() and not engine.card_lease._uses
    finally:
        job.cancel()
        await asyncio.gather(job, return_exceptions=True)
        await engine.shutdown()
    await nothing_left()


@pytest.mark.asyncio
@pytest.mark.usefixtures("fast")
async def test_a_cancel_after_the_job_unwound_leaves_a_server_another_use_opened_since_running(tmp_path, monkeypatch):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=WORDS, whisper=False)
    seen = _record_stops(engine, monkeypatch)
    started = _hang_on_the_run(engine, monkeypatch)
    box, done = {}, asyncio.Event()
    job = asyncio.create_task(_the_job(engine, svc, await _track_path(svc, tid), box, started))
    other = None
    try:
        await asyncio.wait_for(started.wait(), BOUND)
        other = asyncio.create_task(hold_open(engine.card_lease, "someone else's run", done))
        await until(lambda: len(engine.card_lease._uses) == 3)   # the job's, the align's, the other's
        job.cancel()
        await asyncio.gather(job, return_exceptions=True)
        await until(lambda: box["task"].done())
        assert seen == [] and engine.alive(), "a server somebody uses is not ours to stop"
    finally:
        done.set()
        if other is not None:
            await asyncio.wait_for(other, BOUND)
        await engine.shutdown()
    await nothing_left()


# -- P1-2: a stop that did not take is not swallowed ------------------------------------------------------------------

async def _take_then(svc, tid, engine, language, wait_s):
    """A Russian take heard on audio.cpp inside the job's own use, then `language`'s take."""
    path = await _track_path(svc, tid)
    first = await svc._music_words_on_audiocpp(path, purpose="music Align", language="ru", wait_s=wait_s)
    assert first is not None and engine.alive()
    return await svc._music_words_on_audiocpp(path, purpose="music Align", language=language, wait_s=wait_s)


@pytest.mark.asyncio
@pytest.mark.usefixtures("fast")
@pytest.mark.parametrize("how", ["raise", "stay"])
@pytest.mark.parametrize("wait_s, code", [(None, "engine_busy"), (0.0, "card_busy")])
async def test_inside_the_jobs_lease_a_stop_that_did_not_take_refuses_and_whisper_does_not_load(
        tmp_path, monkeypatch, how, wait_s, code):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=WORDS)
    failing = []
    seen = _record_stops(engine, monkeypatch, fail=lambda: how if failing else None)
    done = asyncio.Event()
    holder = asyncio.create_task(hold_open(engine.card_lease, "music job J", done))
    try:
        await until(lambda: engine.card_lease._uses)
        with card_lease.ask_beside(engine.card_lease):
            path = await _track_path(svc, tid)
            assert await svc._music_words_on_audiocpp(path, purpose="music Align", language="ru", wait_s=wait_s)
            failing.append(True)
            with pytest.raises(MusicLibraryError) as err:
                await svc._music_words_on_audiocpp(path, purpose="music Align", language="de", wait_s=wait_s)
        assert err.value.code == code and svc.whisper_runs == []
        assert seen == [("swap", True)] and engine.alive(), "the stop was asked for, kept the grant, and did not take"
    finally:
        done.set()
        await asyncio.wait_for(holder, BOUND)
        await engine.shutdown()
    await nothing_left()


@pytest.mark.asyncio
@pytest.mark.usefixtures("fast")
async def test_inside_the_jobs_lease_a_stop_that_took_loads_whisper_as_before(tmp_path, monkeypatch):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=WORDS)
    seen = _record_stops(engine, monkeypatch)
    done = asyncio.Event()
    holder = asyncio.create_task(hold_open(engine.card_lease, "music job J", done))
    try:
        await until(lambda: engine.card_lease._uses)
        with card_lease.ask_beside(engine.card_lease):
            assert await _take_then(svc, tid, engine, "de", None) is None
        assert seen == [("swap", True)] and not engine.alive() and engine.card_lease.granted
    finally:
        done.set()
        await asyncio.wait_for(holder, BOUND)
        await engine.shutdown()
    await nothing_left()


# -- P1-3: Auto-align does not evict a warm server that is not warm for the words -------------------------------------

@pytest.mark.asyncio
@pytest.mark.usefixtures("fast")
@pytest.mark.parametrize("setting, stopped", [("gigaam_asr", True), ("whisper", False), ("qwen3_asr", False)])
async def test_a_no_wait_take_on_whisper_stops_a_warm_audio_cpp_only_when_gigaam_is_the_chosen_transcriber(
        tmp_path, monkeypatch, setting, stopped):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=WORDS)
    path = await _track_path(svc, tid)
    try:
        assert await svc._music_words_on_audiocpp(path, purpose="music Auto-align", language="ru", wait_s=0.0)
        svc.settings.values["lyrics_transcriber"] = setting
        assert await svc._music_words_on_audiocpp(path, purpose="music Auto-align", language="de", wait_s=0.0) is None
        assert engine.alive() is not stopped
    finally:
        await engine.shutdown()
    await nothing_left()


@pytest.mark.asyncio
@pytest.mark.usefixtures("fast")
@pytest.mark.parametrize("loaded, stopped", [
    ({ac.GIGAAM_ASR_MODEL_ID: "g"}, True),                                  # what the batch left
    ({ac.MEL_BAND_ROFORMER_MODEL_ID: "m"}, True),                           # separation alone
    ({ac.ACE_MUSIC_MODEL_ID: "a"}, False),                                  # a generator someone may use next
    ({ac.GIGAAM_ASR_MODEL_ID: "g", ac.ACE_MUSIC_MODEL_ID: "a"}, False),    # any generator among them
    ({}, False),                                                            # nothing said to be loaded
])
async def test_a_no_wait_take_on_whisper_leaves_a_warm_audio_cpp_with_a_generator_loaded_alone(
        tmp_path, monkeypatch, loaded, stopped):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=WORDS)
    path = await _track_path(svc, tid)
    try:
        assert await svc._music_words_on_audiocpp(path, purpose="music Auto-align", language="ru", wait_s=0.0)
        monkeypatch.setattr(engine, "status_models", lambda: dict(loaded))
        assert await svc._music_words_on_audiocpp(path, purpose="music Auto-align", language="de", wait_s=0.0) is None
        assert engine.alive() is not stopped
    finally:
        await engine.shutdown()
    await nothing_left()


# -- P2: the checks and the stop are one step; a start, a stop or a yield under way is not interrupted -------------

@pytest.mark.asyncio
@pytest.mark.usefixtures("fast")
@pytest.mark.parametrize("busy", ["the lock", "starting", "draining"])
async def test_a_no_wait_take_does_not_stop_audio_cpp_while_it_starts_stops_or_yields(tmp_path, monkeypatch, busy):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=WORDS)
    path = await _track_path(svc, tid)
    lease = engine.card_lease
    try:
        assert await svc._music_words_on_audiocpp(path, purpose="music Auto-align", language="ru", wait_s=0.0)
        if busy == "the lock":
            async with engine._the_lock():
                assert await asyncio.wait_for(
                    svc._music_words_on_audiocpp(path, purpose="music Auto-align", language="de", wait_s=0.0),
                    BOUND) is None
                assert engine.alive(), "a stop would wait for the lock, then stop what the other step started"
        else:
            setattr(lease, "_starting" if busy == "starting" else "_draining", True)
            try:
                assert await svc._music_words_on_audiocpp(path, purpose="music Auto-align", language="de",
                                                          wait_s=0.0) is None
                assert engine.alive()
            finally:
                setattr(lease, "_starting" if busy == "starting" else "_draining", False)
        # the neighbour: free again, it is stopped
        assert await svc._music_words_on_audiocpp(path, purpose="music Auto-align", language="de", wait_s=0.0) is None
        assert not engine.alive()
    finally:
        await engine.shutdown()
    await nothing_left()


# -- P3: beside a job on another engine whose stop of audio.cpp did not take ---------------------------------------

@pytest.mark.asyncio
@pytest.mark.usefixtures("fast")
@pytest.mark.parametrize("wait_s, stopped", [(0.0, True), (None, False)])
async def test_beside_another_engines_job_a_warm_audio_cpp_left_by_a_failed_stop_goes_before_a_no_wait_whisper(
        tmp_path, monkeypatch, wait_s, stopped):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=WORDS)
    failing = [True]
    seen = _record_stops(engine, monkeypatch, fail=lambda: "raise" if failing else None)
    job = music("yue2")
    done = asyncio.Event()
    holder = asyncio.create_task(hold_open(job.lease, "music job J", done))
    try:
        await until(lambda: job.lease._uses)
        path = await _track_path(svc, tid)
        with card_lease.ask_beside(job.lease):
            # the run's own stop (the card goes back to the job) fails: audio.cpp stays warm
            assert await svc._music_words_on_audiocpp(path, purpose="music Align", language="ru", wait_s=wait_s)
            assert engine.alive() and seen == [("swap", False)]
            failing.clear()
            assert await svc._music_words_on_audiocpp(path, purpose="music Align", language="de", wait_s=wait_s) is None
        assert engine.alive() is not stopped, "a no-wait call clears it; a waiting one leaves it to the lease"
        assert seen == ([("swap", False)] * 2 if stopped else [("swap", False)])
    finally:
        done.set()
        await asyncio.wait_for(holder, BOUND)
        await engine.shutdown()
    await nothing_left()


# -- P3: Align reads the lyrics' language for every transcriber (Whisper is told it) -------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("setting, reads", [("whisper", 1), ("qwen3_asr", 1), ("gigaam_asr", 1)])
async def test_a_manual_align_reads_the_lyrics_language_whatever_transcriber_is_chosen(tmp_path, monkeypatch, setting, reads):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber=setting, modes=WORDS)
    calls = []
    real = svc._music_lyrics_align_will_use

    async def counted(lyrics, track_id):
        calls.append(track_id)
        return await real(lyrics, track_id)
    monkeypatch.setattr(svc, "_music_lyrics_align_will_use", counted)
    try:
        track = await _track_path(svc, tid)
        track.with_suffix(".lrc").write_text(
            "\n".join(f"[00:{i:02d}.00]{line}" for i, line in enumerate(RU.splitlines())) + "\n", encoding="utf-8")
        try:
            await svc.align_music_lyrics(track_id=tid, overwrite_manual=True)
        except Exception:
            pass
        assert len(calls) == reads
        if setting == "whisper":
            assert [run["language"] for run in svc.whisper_runs] == ["ru"]
    finally:
        await engine.shutdown()
