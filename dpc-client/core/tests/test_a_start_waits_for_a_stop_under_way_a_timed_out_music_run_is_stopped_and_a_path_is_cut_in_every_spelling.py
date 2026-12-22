"""Second review of a8b03161 (Anti, Zcode), audio.cpp:

- **A start looks at a running server under the engine's lock**, as the base start does: a stop holds it while it
  unloads and signals, and a job that arrived meanwhile neither posts beside the unload nor into a child that is
  being signalled; it waits, then finds the server kept (the stop stood down) or gone (a start on the kept grant).
- **A music run whose request timed out at the server stops it**, as a cancel does; a refusal does not.
- **The stop and the grant's return after a music run survive a second cancel** in the work folder's removal.
- **An ffmpeg error loses every path in every spelling** (a space in the user's folder, another case, the resolved
  form, the folder alone, the ffmpeg binary), and a folder that cannot be made carries none either.

Server: `_fake_audiocpp_server.py`; Whisper is the stand-in of the sibling tests.
"""

import asyncio
import threading
from pathlib import Path

import pytest

from dpc_client_core.music import audiocpp as ac, engine_base
from dpc_client_core.music.engine_base import MusicEngineError
from dpc_client_core.music.identity import MediaTools
from dpc_client_core.music.library import MusicLibraryError

from tests._card_lease_helpers import BOUND, fast, nothing_left, until  # noqa: F401
from tests.test_align_auto_align_and_section_words_hear_on_audio_cpp_when_it_is_the_chosen_transcriber import (
    WORDS, _rig, _track_path,
)
from tests.test_lyrics_transcribe_uses_the_chosen_transcriber_on_the_separated_vocals import _runs, _setup
from tests.test_the_audio_cpp_server_is_started_by_dpc_and_unloads_its_model_when_it_lets_go_of_the_card import starts

HOME = "C:/Users/<user> name"


async def _warm(svc, tid):
    path = await _track_path(svc, tid)
    assert await svc._music_words_on_audiocpp(path, purpose="music Auto-align", language="ru", wait_s=0.0)
    return path


async def _a_job_that_starts(engine, models, started: asyncio.Event, release: asyncio.Event):
    """A job as the runner takes it: the use first, then the start (which answers at once on a server that is up)."""
    async with engine.in_use("a job", wait_s=BOUND):
        await engine.start(models=models)
        started.set()
        await release.wait()


# -- P1: a start meets a stop under way ---------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.usefixtures("fast")
async def test_a_start_that_comes_while_the_stop_unloads_waits_and_finds_the_server_kept(tmp_path, monkeypatch):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=WORDS)
    path = await _warm(svc, tid)
    models = list(engine._wanted.values())
    started, release, job, during = asyncio.Event(), asyncio.Event(), None, []
    real = engine.unload_all_models

    async def unload(**kw):
        nonlocal job
        job = asyncio.create_task(_a_job_that_starts(engine, models, started, release))
        await until(lambda: engine.card_lease._uses and engine.busy)
        await asyncio.sleep(0.1)                  # a start that did not wait would have answered within a tick
        during.append(started.is_set())
        return await real(**kw)
    monkeypatch.setattr(engine, "unload_all_models", unload)
    try:
        with pytest.raises(MusicLibraryError) as err:
            await svc._music_words_on_audiocpp(path, purpose="music Auto-align", language="de", wait_s=0.0)
        assert err.value.code == "card_busy" and during == [False], "the start waited for the unload and the stop"
        await until(started.is_set)
        assert engine.alive() and engine.state == "running" and len(starts(record)) == 1, "the server was kept"
        assert engine.card_lease.granted
    finally:
        release.set()
        if job is not None:
            await asyncio.wait_for(job, BOUND)
        await engine.shutdown()
    await nothing_left()


@pytest.mark.asyncio
@pytest.mark.usefixtures("fast")
async def test_a_start_that_comes_while_the_child_is_signalled_waits_and_starts_a_new_one_on_the_kept_grant(
        tmp_path, monkeypatch):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=WORDS)
    path = await _warm(svc, tid)
    models = list(engine._wanted.values())
    started, release, job, during = asyncio.Event(), asyncio.Event(), None, []
    real = engine._stop_proc

    async def stop_proc(proc, why):
        nonlocal job
        job = asyncio.create_task(_a_job_that_starts(engine, models, started, release))
        await until(lambda: engine.card_lease._uses and engine.busy)
        await asyncio.sleep(0.1)
        during.append(started.is_set())
        return await real(proc, why)
    monkeypatch.setattr(engine, "_stop_proc", stop_proc)
    try:
        assert await svc._music_words_on_audiocpp(path, purpose="music Auto-align", language="de", wait_s=0.0) is None
        assert during == [False], "the start did not post into the child being signalled"
        await until(started.is_set)
        assert len(starts(record)) == 2 and engine.alive() and engine.state == "running"
        assert engine.card_lease.granted and engine.card_lease._uses, "the job's start went on the kept grant"
    finally:
        release.set()
        if job is not None:
            await asyncio.wait_for(job, BOUND)
        await engine.shutdown()
    await nothing_left()


@pytest.mark.asyncio
@pytest.mark.usefixtures("fast")
async def test_a_start_on_an_idle_warm_server_answers_at_once_and_starts_nothing(tmp_path, monkeypatch):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=WORDS)
    await _warm(svc, tid)
    try:
        await asyncio.wait_for(engine.start(models=list(engine._wanted.values())), BOUND)
        assert len(starts(record)) == 1 and engine.alive() and not engine._the_lock().locked()
    finally:
        await engine.shutdown()
    await nothing_left()


# -- P2: a music run that timed out at the server -----------------------------------------------------------------------


async def _timing_out(tmp_path, monkeypatch, *, modes, slow_model=None):
    """A rig whose requests of `slow_model` take 30 s at the server and are given 0.5 s; the others are given 30 s."""
    monkeypatch.setenv("FAKE_AUDIOCPP_SLOW_S", "30")
    if slow_model:
        monkeypatch.setenv("FAKE_AUDIOCPP_SLOW_MODEL", slow_model)
    svc, tid, record, engine = await _setup(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=modes)
    monkeypatch.setattr(ac, "upload_timeout_s", lambda size: 0.0)
    # The fake server runs on the CPU, where the separation has a limit of its own (minutes, by the track's length).
    monkeypatch.setattr(ac, "mel_band_roformer_cpu_timeout_s", lambda duration_s: 0.0)
    monkeypatch.setattr(engine_base, "STOP_GRACE_S", 1.0)   # the fake finishes its 30 s run before it stops: the kill ends it
    monkeypatch.setattr(engine, "_load_timeout_s", lambda model_id: 0.5 if model_id == slow_model else 30.0)
    seen = []
    real = engine.stop

    async def stop(reason="ui_stop", **kw):
        seen.append(reason)
        return await real(reason, **kw)
    monkeypatch.setattr(engine, "stop", stop)
    return svc, tid, record, engine, seen


@pytest.mark.asyncio
@pytest.mark.usefixtures("fast")
@pytest.mark.parametrize("slow_model", [ac.MEL_BAND_ROFORMER_MODEL_ID, ac.GIGAAM_ASR_MODEL_ID])
async def test_a_music_request_that_timed_out_at_the_server_stops_it_whichever_request_it_was(
        tmp_path, monkeypatch, slow_model):
    svc, tid, record, engine, seen = await _timing_out(
        tmp_path, monkeypatch, modes="separation,gigaam_words,slow_run", slow_model=slow_model)
    path = await _track_path(svc, tid)
    try:
        with pytest.raises(MusicLibraryError) as err:
            await svc._music_transcribe_on_audiocpp("gigaam_asr", path, words=True)
        assert err.value.code == "transcription_failed"
        assert [r["model"] for r in _runs(record)][-1] == slow_model
        assert seen == [ac.CANCEL_STOP] and not engine.alive() and not engine.card_lease.granted
    finally:
        await engine.shutdown()
    await nothing_left()


@pytest.mark.asyncio
@pytest.mark.usefixtures("fast")
async def test_a_music_request_the_server_refused_leaves_it_running(tmp_path, monkeypatch):
    svc, tid, record, engine, seen = await _timing_out(tmp_path, monkeypatch, modes="separation,gigaam_words,fail_run")
    path = await _track_path(svc, tid)
    try:
        with pytest.raises(MusicLibraryError) as err:
            await svc._music_transcribe_on_audiocpp("gigaam_asr", path, words=True)
        assert err.value.code == "transcription_failed"
        assert seen == [] and engine.alive(), "a refusal leaves nothing running on the server"
    finally:
        await engine.shutdown()
    await nothing_left()


# -- P2: a second cancel in the work folder's removal -----------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.usefixtures("fast")
@pytest.mark.parametrize("second_cancel", [False, True])
async def test_a_cancel_stops_the_server_and_returns_the_grant_also_when_cancelled_again_in_the_folders_removal(
        tmp_path, monkeypatch, second_cancel):
    svc, tid, record, engine, seen = await _timing_out(tmp_path, monkeypatch, modes="separation,gigaam_words,slow_run")
    monkeypatch.setattr(engine, "_load_timeout_s", lambda model_id: 30.0)
    path = await _track_path(svc, tid)
    entered, go = threading.Event(), threading.Event()
    real_release = engine.release_work_dir

    def release(folder):
        entered.set()
        assert go.wait(BOUND * 2)
        real_release(folder)
    monkeypatch.setattr(engine, "release_work_dir", release)
    call = asyncio.create_task(svc._music_transcribe_on_audiocpp("gigaam_asr", path, words=True))
    try:
        await until(lambda: _runs(record))               # the request is at the server
        call.cancel()
        await until(entered.is_set)                      # the finally is removing the work folder
        if second_cancel:
            call.cancel()
        go.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(call, 30)
        assert seen == [ac.CANCEL_STOP] and not engine.alive() and not engine.card_lease.granted
    finally:
        go.set()
        await engine.shutdown()
    await nothing_left()


# -- P2: a path in every spelling ---------------------------------------------------------------------------------------------


SOURCE = Path(HOME) / "Music" / "a b.ogg"
FFMPEG = "C:/Program Files/ffmpeg/bin/ffmpeg.exe"


@pytest.mark.parametrize("text, kept", [
    (f"Error opening input file {SOURCE}.\nInvalid data", "a b.ogg"),
    (f"{str(SOURCE).replace('/', chr(92))}: Invalid data found", "a b.ogg"),                 # backslashes
    (f"{SOURCE}: Invalid data found".lower(), "a b.ogg"),                                   # another case
    (f"Error opening input file {SOURCE}.".upper(), "A B.OGG"),
    (f"Could not write to {HOME}/Music: Permission denied", "Permission denied"),             # the folder alone
    (f"Could not write to {HOME}\\Music\\: Permission denied", "Permission denied"),
    (f"{HOME}/Music/other song.wav: Invalid data", "other song.wav"),                         # a sibling file
    (f"{FFMPEG}: Invalid data", "Invalid data"),                                              # the binary
    (f"{FFMPEG.replace('/', chr(92))} crashed", "crashed"),
])
def test_a_path_with_a_space_in_the_users_folder_leaves_no_tail_in_any_spelling(text, kept):
    out = ac._without_paths(text, SOURCE, FFMPEG)
    assert kept.lower() in out.lower()
    for leak in ("<user>", "name", "users", "program files", "music", "bin"):
        assert leak not in out.lower().replace("other song.wav", "").replace("a b.ogg", ""), (leak, out)


def test_the_resolved_spelling_of_a_relative_path_is_cut_too(tmp_path, monkeypatch):
    folder = tmp_path / "user name" / "Music"
    folder.mkdir(parents=True)
    (folder / "a b.ogg").write_bytes(b"x")
    monkeypatch.chdir(tmp_path)
    source = Path("user name") / "Music" / "a b.ogg"
    out = ac._without_paths(f"Error opening input file {source.resolve()}: Invalid data", source)
    assert out == "Error opening input file a b.ogg: Invalid data"
    assert ac._without_paths(f"Could not read {source.resolve().parent}", source) == "Could not read "


@pytest.mark.parametrize("text, given", [
    ("a bad a thing", (Path("a/b.ogg"),)),                       # a relative folder named `a` is not cut out of a sentence
    ("ffmpeg version 7: Invalid data", ("ffmpeg",)),             # a binary found on PATH has no folder to cut
    ("nothing to cut: a/b and c", ()),
    ("Stream map '0:a:0' matches no streams.", (SOURCE, "")),
])
def test_text_with_no_path_in_it_is_left_as_it_is(text, given):
    assert ac._without_paths(text, *given) == text


def _failing(stderr: str, ffmpeg=FFMPEG):
    class Failing:
        returncode = 1

    Failing.stderr = stderr.encode()
    return MediaTools(ffmpeg=ffmpeg, ffprobe=None, runner=lambda cmd, *, timeout: Failing())


def test_a_failed_conversion_of_a_file_in_a_folder_with_a_space_loses_every_path(tmp_path):
    dest = tmp_path / "temp" / "in.wav"
    stderr = (f"[in#0] Error opening input: No such file\n{SOURCE}: Invalid data\nwhile {FFMPEG} wrote {dest}\n"
              f"{HOME}/Music/neighbour.ogg")
    with pytest.raises(MusicEngineError) as err:
        ac.decode_to_wav(SOURCE, dest, rate=16000, channels=1, tools=_failing(stderr))
    message = err.value.message
    assert err.value.code == "decode_failed" and "a b.ogg" in message and "Invalid data" in message
    for leak in ("<user>", "Users", "Program Files", str(tmp_path), "Music/"):
        assert leak not in message, (leak, message)


# -- P3: a folder that cannot be made ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["in.wav", "deeper/in.wav"])
def test_a_folder_that_cannot_be_made_is_a_decode_failure_with_no_path(tmp_path, name):
    blocker = tmp_path / "blocker"
    blocker.write_bytes(b"a file where the folder should be")
    with pytest.raises(MusicEngineError) as err:
        ac.decode_to_wav(SOURCE, blocker / name, rate=16000, channels=1, tools=_failing(""))
    assert err.value.code == "decode_failed" and "a b.ogg" in err.value.message
    assert str(tmp_path) not in err.value.message and "blocker" not in err.value.message
