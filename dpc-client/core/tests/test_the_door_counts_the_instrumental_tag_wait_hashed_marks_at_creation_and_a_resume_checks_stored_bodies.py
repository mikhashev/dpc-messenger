"""Zcode #214 on follow-up 22 (follow-up 23).

- 1. The door did not count the instrumental adapter's tag that the `/synth` body carries when there are no
  lyrics, so a text job at the ceiling passed the door and was refused only at the run.
- 2. `wait_hashed` saw a scan only once its coroutine ran: a `rescan_all`, `rescan_folder` or poll-pass task
  created but not yet stepped was invisible.
- 3. A job whose `/synth` bodies were written before the ceiling existed resumed and went to the engine unchecked.
"""

import asyncio
import gc
import json
import threading
import time

import pytest

from dpc_client_core.music import job_schemas as js
from dpc_client_core.music import yue2_adapters as y2
from dpc_client_core.music.identity import MediaTools
from dpc_client_core.music.jobs import MusicJobError
from dpc_client_core.music.library import MusicLibrary
from dpc_client_core.music.runner import build_yue2_audiocpp_body
from tests._yue2_helpers import DualRig, install_both, yue2_env, yue2_params


# -- 1: the door counts the instrumental tag ----------------------------------------------------------------


def _longest_style_that_fits(lyrics, duration=180):
    lo, hi = 1, 200_000
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if js.yue2_text_overflow("a" * mid, lyrics, duration) is None:
            lo = mid
        else:
            hi = mid - 1
    return lo


def test_the_tag_has_one_source_the_body_and_the_door_share():
    assert y2.INSTRUMENTAL_LYRICS is js.YUE2_INSTRUMENTAL_LYRICS
    body = json.loads(build_yue2_audiocpp_body(
        {"style": "x", "lyrics": y2.INSTRUMENTAL_LYRICS, "duration_s": 60, "backbone": js.YUE2_STOCK}, 1))
    assert body["request"]["lyrics"] == js.YUE2_INSTRUMENTAL_LYRICS


def test_an_instrumental_text_job_at_the_ceiling_is_refused_at_the_door_not_only_at_the_run():
    n = _longest_style_that_fits("")                       # the style fits with no lyrics and no tag...
    assert js.yue2_text_overflow("a" * n, js.YUE2_INSTRUMENTAL_LYRICS, 180) is not None   # ...but not with the tag
    with pytest.raises(js.SongParamsError) as err:
        js.normalize_params_from_text({"lyrics": None, "style": "a" * n})
    assert err.value.code == "context_exceeded" and err.value.field == "lyrics"
    # the tag's width less leaves the room
    assert js.normalize_params_from_text({"lyrics": None, "style": "a" * (n - len(js.YUE2_INSTRUMENTAL_LYRICS))})
    # a job with lyrics is counted on its own lyrics, as before
    assert js.normalize_params_from_text({"lyrics": "", "style": "a" * 5} | {"lyrics": "la"})["lyrics"] == "la"


# -- 2: wait_hashed marks a scan at the call that creates it ------------------------------------------------


def _library(home):
    return MusicLibrary(home, tools=MediaTools(ffmpeg=None, ffprobe=None), save_delay_s=0.01)


@pytest.mark.parametrize("which", ["rescan_all", "rescan_folder", "poll_pass"])
@pytest.mark.asyncio
async def test_wait_hashed_sees_a_scan_task_created_but_not_yet_run(tmp_path, monkeypatch, which):
    music = tmp_path / "Music"
    music.mkdir()
    (music / "a.mp3").write_bytes(b"a" * 64)
    lib = _library(tmp_path / "dpc")
    await lib.open()
    try:
        folder = await lib.add_folder(str(music), scan=False)
        await lib.wait_hashed()
        gate = asyncio.Event()
        real = lib._rescan_folder_locked

        async def slow(folder_id):
            await gate.wait()
            return await real(folder_id)

        monkeypatch.setattr(lib, "_rescan_folder_locked", slow)
        if which == "rescan_all":
            scan = asyncio.ensure_future(lib.rescan_all())
        elif which == "rescan_folder":
            scan = asyncio.ensure_future(lib.rescan_folder(folder["id"]))
        else:
            scan = asyncio.ensure_future(lib._poll_pass())
        # no yield since the task was created: its coroutine has not taken a step
        assert lib._scans_running
        with pytest.raises(asyncio.TimeoutError):
            await lib.wait_hashed(timeout=0.05)
        gate.set()
        await lib.wait_hashed()
        assert scan.done()
        assert [e["hash_state"] for e in lib.list_entries()] == ["done"]
        assert not lib._scans_running
    finally:
        await lib.stop()


@pytest.mark.asyncio
async def test_a_scan_coroutine_dropped_without_running_does_not_hold_wait_hashed(tmp_path):
    lib = _library(tmp_path / "dpc")
    await lib.open()
    try:
        coro = lib.rescan_all()
        assert lib._scans_running
        coro.close()                      # never stepped
        del coro
        import gc
        gc.collect()
        assert not lib._scans_running
        await lib.wait_hashed(timeout=1.0)
    finally:
        await lib.stop()


# -- 3: a resume checks the bodies already on disk ----------------------------------------------------------


@pytest.mark.asyncio
async def test_a_resume_with_pre_upgrade_synth_body_preserves_seed_and_filters_legacy_payloads(tmp_path, monkeypatch):
    from dpc_client_core.music import audiocpp as ac
    from dpc_client_core.music.runner import yue2_request_name

    yue2_env(monkeypatch)
    home = tmp_path / "dpc"
    install_both(home)
    async with DualRig(home, start_runner=False) as rig:
        job = rig.store.create_job("generate_from_text", yue2_params())
        legacy_name = yue2_request_name(1)
        legacy_body = json.dumps({"style": "indie", "lyrics": "la", "duration": 60, "seed": 777}).encode()
        await rig.runner._call(rig.store.write_payload, job["id"], legacy_name, legacy_body, endpoint="/synth")
        resumed = rig.store.get_job(job["id"])
        model_id = ac.yue2_model_id(js.YUE2_STOCK)
        build = lambda p, s: build_yue2_audiocpp_body(p, s)
        seed = await rig.runner._ace_music_payloads(resumed, build, model_id=model_id)
        assert seed == 777
        after = rig.store.get_job(job["id"])
        names = {p["name"] for p in after["payloads"]}
        assert legacy_name in names
        assert any(n.startswith("run.") and n.endswith(".request.json") for n in names)
        await rig.runner.run_job(job["id"])
        done = rig.store.get_job(job["id"])
        assert done["state"] == js.REVIEW, done["state_reason"]
        # Legacy synth.v* payloads are excluded from sidecar/provenance payloads
        sidecar = json.loads(next((home / "music" / "generated" / job["id"]).glob("*_v1.json")).read_text(encoding="utf-8"))
        assert not any(k.startswith("synth.v") for k in (sidecar.get("payloads") or {}))


@pytest.mark.asyncio
async def test_a_resume_with_bodies_that_fit_reuses_them_and_the_seed(tmp_path, monkeypatch):
    from dpc_client_core.music import audiocpp as ac

    yue2_env(monkeypatch)
    home = tmp_path / "dpc"
    install_both(home)
    async with DualRig(home, start_runner=False) as rig:
        job = rig.store.create_job("generate_from_text", yue2_params())
        model_id = ac.yue2_model_id(js.YUE2_STOCK)
        build = lambda p, s: build_yue2_audiocpp_body(p, s)
        seed = await rig.runner._ace_music_payloads(job, build, model_id=model_id)
        again = await rig.runner._ace_music_payloads(rig.store.get_job(job["id"]), build, model_id=model_id)
        assert again == seed


# -- 4: follow-up 24 (Zcode #217): finalizer wakes loop & resume refuses corrupt /synth bodies ---------------


@pytest.mark.asyncio
async def test_a_scan_coroutine_dropped_on_a_worker_thread_wakes_wait_hashed_immediately(tmp_path):
    lib = _library(tmp_path / "dpc")
    await lib.open()
    loop = asyncio.get_running_loop()
    thread_ids = []
    real_call_soon_threadsafe = loop.call_soon_threadsafe
    threadsafe_calls = []

    def spy_threadsafe(callback, *args, **kwargs):
        threadsafe_calls.append(threading.get_ident())
        return real_call_soon_threadsafe(callback, *args, **kwargs)

    loop.call_soon_threadsafe = spy_threadsafe
    try:
        coro = lib.rescan_all()
        [marker] = list(lib._scans_running)
        real_set_result = marker.set_result

        def spy_set_result(value):
            thread_ids.append(threading.get_ident())
            return real_set_result(value)

        marker.set_result = spy_set_result
        holder = [coro]
        del coro

        wait_task = asyncio.create_task(lib.wait_hashed(timeout=3.0))
        await asyncio.sleep(0.02)  # wait_hashed is now blocked waiting on marker
        released_at = []

        def drop_off_loop():
            time.sleep(0.05)
            c = holder.pop()
            c.close()
            del c
            gc.collect()
            released_at.append(time.monotonic())

        t = threading.Thread(target=drop_off_loop)
        t.start()
        try:
            await wait_task
            woke_at = time.monotonic()
        finally:
            t.join(timeout=2.0)
        assert released_at and (woke_at - released_at[0]) < 0.4
        assert thread_ids == [threading.get_ident()], "marker.set_result must run on the event loop thread"
        assert threadsafe_calls, "off-loop finalizer must wake the loop via call_soon_threadsafe"
        assert not lib._scans_running
    finally:
        loop.call_soon_threadsafe = real_call_soon_threadsafe
        await lib.stop()


def test_a_scan_coroutine_dropped_after_loop_closes_does_not_raise(tmp_path, monkeypatch):
    import sys

    lib = _library(tmp_path / "dpc")
    coro = None
    loop = asyncio.new_event_loop()
    try:
        async def setup():
            nonlocal coro
            await lib.open()
            coro = lib.rescan_all()
            [marker] = list(lib._scans_running)
            marker.add_done_callback(lambda _fut: None)
            assert lib._scans_running
            await lib.stop()

        loop.run_until_complete(setup())
    finally:
        loop.close()

    unraisable = []
    monkeypatch.setattr(sys, "unraisablehook", unraisable.append)
    coro.close()
    del coro
    gc.collect()
    assert not unraisable
    assert not lib._scans_running


def _write_corrupt_resume_payload(rig, job_id, name, content):
    path = rig.store.payload_path(job_id, name)
    if content is None:
        path.unlink()
    else:
        path.write_bytes(content)


@pytest.mark.parametrize("case, content", [
    ("missing_file", None),
    ("bad_json", b"{not valid json"),
    ("invalid_utf8", b"\xff\xfe\xfd"),
    ("non_object_list", b"[]"),
    ("non_object_str", b'"just a string"'),
    ("non_object_int", b"123"),
    ("non_object_null", b"null"),
    ("missing_seed", json.dumps({"model": "yue2-stock", "request": {"style": "indie", "lyrics": "la", "duration": 60}}).encode()),
    ("bad_seed", json.dumps({"model": "yue2-stock", "request": {"style": "indie", "lyrics": "la", "duration": 60, "seed": "bad"}}).encode()),
])
@pytest.mark.asyncio
async def test_a_resume_with_missing_or_corrupt_stored_synth_body_is_refused_cleanly(tmp_path, monkeypatch, case, content):
    yue2_env(monkeypatch)
    home = tmp_path / "dpc"
    install_both(home)
    async with DualRig(home, start_runner=False) as rig:
        job = rig.store.create_job("generate_from_text", yue2_params(variants=1))
        name = await rig.runner._ace_step_request_name(job, 1, None)
        build = lambda p, s: build_yue2_audiocpp_body(p, s)
        await rig.runner._call(rig.store.write_payload, job["id"], name, build(job["params"], 42), endpoint="/v1/tasks/run")
        _write_corrupt_resume_payload(rig, job["id"], name, content)
        resumed = rig.store.get_job(job["id"])
        with pytest.raises(MusicJobError) as err:
            await rig.runner._ace_music_payloads(resumed, build)
        assert err.value.code == "invalid_payload", case
        assert err.value.message.startswith("invalid_payload:"), case

        await rig.runner.run_job(job["id"])
        refused = rig.store.get_job(job["id"])
        assert refused["state"] == js.UNSUPPORTED, case
        assert "invalid_payload" in (refused.get("state_reason") or ""), case
        assert "internal error" not in (refused.get("state_reason") or "").lower(), case


@pytest.mark.parametrize("case, content", [
    ("missing_file", None),
    ("bad_json", b"{not valid json"),
    ("bad_seed", json.dumps({"model": "yue2-stock", "request": {"lyrics": "la", "seed": "bad", "options": {"style": "indie"}}}).encode()),
    ("bad_request", json.dumps({"model": "yue2-stock", "request": "nope"}).encode()),
    ("empty_style", json.dumps({"model": "yue2-stock", "request": {"lyrics": "la", "seed": 43, "options": {"style": "   "}}}).encode()),
])
@pytest.mark.asyncio
async def test_a_resume_checks_second_variant_stored_body_too(tmp_path, monkeypatch, case, content):
    record = tmp_path / "posts"
    yue2_env(monkeypatch, record=record)
    home = tmp_path / "dpc"
    install_both(home)
    async with DualRig(home, start_runner=False) as rig:
        job = rig.store.create_job("generate_from_text", yue2_params(variants=2))
        name1 = await rig.runner._ace_step_request_name(job, 1, None)
        name2 = await rig.runner._ace_step_request_name(job, 2, None)
        build = lambda p, s: build_yue2_audiocpp_body(p, s)
        await rig.runner._call(rig.store.write_payload, job["id"], name1, build(job["params"], 42), endpoint="/v1/tasks/run")
        await rig.runner._call(rig.store.write_payload, job["id"], name2, build(job["params"], 43), endpoint="/v1/tasks/run")
        _write_corrupt_resume_payload(rig, job["id"], name2, content)
        await rig.runner.run_job(job["id"])
        refused = rig.store.get_job(job["id"])
        assert refused["state"] == js.UNSUPPORTED, case
        assert "invalid_payload" in (refused.get("state_reason") or ""), case
        assert not list(record.glob("*-tasks-run.json")) and not rig.yue2.alive()


@pytest.mark.parametrize("job_type, extra", [
    ("generate_from_lyrics", {"engine": "yue2"}),
    ("cover", {"engine": "yue2", "cot": "melody"}),
    ("cover", {"engine": "acestep"}),
], ids=["yue2 from lyrics", "yue2 cover", "acestep cover"])
@pytest.mark.parametrize("content", [None, b"{not valid json"], ids=["missing", "damaged"])
@pytest.mark.asyncio
async def test_a_resumed_song_job_with_a_bad_second_body_is_refused_before_the_card(
        tmp_path, monkeypatch, job_type, extra, content):
    from tests.test_a_song_from_a_library_track_is_a_cover_a_same_style_song_or_a_song_from_its_lyrics import (
        LINES, VERSION, fake_decoder, write_base)

    record = tmp_path / "posts"
    yue2_env(monkeypatch, record=record)
    home = tmp_path / "dpc"
    install_both(home, sheetsage2=True)
    async with DualRig(home, start_runner=False) as rig:
        monkeypatch.setattr(rig.store.capabilities, "unsupported_reason", lambda *a, **k: None)
        monkeypatch.setattr(rig.store.capabilities, "check_params", lambda *a, **k: None)
        rig.runner._decode_control = fake_decoder
        entry = await rig.library.register_generated(
            str(write_base(home / "music" / "Night Drive.wav")), job_id="job_" + "1" * 16, lineage={"variant": 1})
        source = {"kind": "local", "content_hash": entry["content_hash"], "duration_s": 6.0, "title": "Night Drive"}
        job = rig.store.create_job(job_type, {"caption": "indie", "lyrics": LINES, "variants": 2, **extra},
                                   track_id=entry["id"], base_version_id=VERSION, source=source)
        for variant, seed in ((1, 42), (2, 43)):
            body = build_yue2_audiocpp_body({"style": "indie", "lyrics": "la", "duration_s": 60,
                                             "backbone": js.YUE2_STOCK}, seed)
            await rig.runner._call(rig.store.write_payload, job["id"], f"run.v{variant}.request.json", body,
                                   endpoint="/v1/tasks/run")
        _write_corrupt_resume_payload(rig, job["id"], "run.v2.request.json", content)
        await rig.runner.run_job(job["id"])
        refused = rig.store.get_job(job["id"])
        assert refused["state"] == js.UNSUPPORTED, refused
        assert "invalid_payload" in refused["state_reason"] and "run.v2.request.json" in refused["state_reason"]
        assert str(tmp_path) not in refused["state_reason"]
        assert not list(record.glob("*-tasks-run.json")) and not rig.yue2.alive()


@pytest.mark.parametrize("content", [None, b"{not valid json"], ids=["missing", "damaged"])
@pytest.mark.asyncio
async def test_a_resumed_ace_step_text_job_with_a_bad_second_body_is_refused_with_the_reason(
        tmp_path, monkeypatch, content):
    from dpc_client_core.music.runner import build_ace_step_body

    record = tmp_path / "posts"
    yue2_env(monkeypatch, record=record)
    home = tmp_path / "dpc"
    install_both(home)
    async with DualRig(home, start_runner=False) as rig:
        job = rig.store.create_job("generate_from_text", {"engine": "acestep", "lyrics": "la", "style": "indie",
                                                          "duration_s": 30, "variants": 2})
        for variant, seed in ((1, 42), (2, 43)):
            await rig.runner._call(rig.store.write_payload, job["id"], f"run.v{variant}.request.json",
                                   build_ace_step_body(job["params"], seed), endpoint="/v1/tasks/run")
        _write_corrupt_resume_payload(rig, job["id"], "run.v2.request.json", content)
        await rig.runner.run_job(job["id"])
        refused = rig.store.get_job(job["id"])
        assert refused["state"] == js.UNSUPPORTED, refused
        assert "invalid_payload" in refused["state_reason"] and "internal error" not in refused["state_reason"].lower()
        assert not list(record.glob("*-tasks-run.json")) and not rig.yue2.alive()
