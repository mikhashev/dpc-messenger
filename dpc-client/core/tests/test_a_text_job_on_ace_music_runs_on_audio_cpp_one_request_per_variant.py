"""ADR-058 decision 4, ACE-MUSIC-V1-FLASH-IS-NOT-IN-THE-MUSIC-PLAYER: a `generate_from_text` job on the engine
`acemusic` runs ACE Music V1 Flash on the audio.cpp server.

The package is registered in the server's config as family `ace_music`, task `gen` (model management off, no
`POST /v1/models/load`) and loads at the first run; each variant is one `POST /v1/tasks/run` with the fields of
audio.cpp's `TaskRequest` (`text`, `lyrics`, `language`, `duration_sec`, `seed`, `num_inference_steps`, and the
sampler in `options`) and seed `seed + i`; each answer (a 48 kHz stereo WAV of the asked length) becomes a take
whose provenance names audio.cpp's build, the package by name and sha256, the weights' licence and the "ACE Music"
credit it asks for. The engine is in the capability report only when the server and the package are both here;
yue2's keys, a song job type and a prompt over the model's 4096 characters are refused before a job exists. The
server is `_fake_audiocpp_server.py`, a real child process (mode `ace_music`).
"""

import asyncio
import hashlib
import io
import json
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from dpc_client_core.managers import music_model_fetcher as mmf
from dpc_client_core.music import audiocpp as ac
from dpc_client_core.music import job_schemas as js
from dpc_client_core.music import provenance as mp_prov
from dpc_client_core.music.capabilities import EngineStatus, MusicCapabilities
from dpc_client_core.music.jobs import MusicJobError, MusicJobStore
from dpc_client_core.music.qa import not_measured_record
from dpc_client_core.music.runner import MusicJobRunner
from tests._music_job_commands_helpers import Service, without_tools
from tests.test_the_audio_cpp_server_is_started_by_dpc_and_unloads_its_model_when_it_lets_go_of_the_card import (
    fake_env, install_binary, make_engine, pin_stand_in, starts,
)

PACKAGE_BYTES = b"GGUF ace music stand-in"
RUSSIAN_LYRICS = "[verse]\nТихо падает снег на крыши домов\n\n[chorus]\nИ город спит, и я не сплю с тобой"


def _package(models_dir: Path, monkeypatch=None, precision: str = "q8_0", data: bytes = PACKAGE_BYTES) -> Path:
    """The package at `precision`; with `monkeypatch`, pinned as it is, so a job's sha256 check passes."""
    path = models_dir / ac.ACE_MUSIC_PRECISIONS[precision].package
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if monkeypatch is not None:
        pin_stand_in(monkeypatch, path, "ace_music", precision)
    return path


def _recorded(record: Path, route: str):
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(record.glob(f"[0-9][0-9][0-9]-{route}.json"))]


def _caps(engine) -> MusicCapabilities:
    stopped = lambda: EngineStatus(state="stopped", reason="ok", supervised=True)  # noqa: E731
    return MusicCapabilities(engines={js.ENGINE_YUE2: stopped, js.ENGINE_ACESTEP: stopped, ac.KEY: engine},
                             ffmpeg_probe=lambda: True)


def _runner(store, engine, svc, home, qa_asked=None):
    def converter(wav: Path, flac: Path, tags: dict):
        flac.parent.mkdir(parents=True, exist_ok=True)
        flac.write_bytes(b"fLaC" + wav.read_bytes())   # the WAV inside, so a test can read what the engine sent
    return MusicJobRunner(
        store, {js.ENGINE_YUE2: SimpleNamespace(alive=lambda: False), ac.KEY: engine}, svc._music, dpc_home=home,
        converter=converter, engine_poll_s=0.05,
        loudness_meter=lambda _p: {"lufs_i": -14.0, "lra": 4.0, "true_peak_dbtp": -1.5, "measured_by": "test",
                                   "measured_at": "2026-12-17T00:00:00Z"},
        qa_meter=lambda _p, **kw: (qa_asked if qa_asked is not None else []).append(kw) or not_measured_record(
            "test", requested_s=kw.get("requested_s"), length_mode=kw.get("length_mode")))


def _flac_stubs():
    return (patch("dpc_client_core.music.runner.read_flac_streaminfo",
                  return_value=SimpleNamespace(sample_rate=48000, channels=2, bits_per_sample=16, total_samples=480000,
                                               duration_s=10.0, md5="0" * 32)),
            patch("dpc_client_core.music.runner.pcm_md5_and_sha256", return_value=("0" * 32, "sha256:" + "1" * 64)))


def _wav_in(flac: Path):
    with wave.open(io.BytesIO(flac.read_bytes()[4:]), "rb") as wf:
        return wf.getframerate(), wf.getnchannels(), wf.getnframes(), wf.readframes(1)


# -- the run -----------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("lyrics,language,sent_language", [
    (RUSSIAN_LYRICS, "ru", "ru"),        # the person's choice
    (RUSSIAN_LYRICS, None, "ru"),        # read from the lyrics, as acestep's is
    (None, None, None),                  # an instrumental: no lyrics, no language (the model sings none)
], ids=["sung, language chosen", "sung, language read from the lyrics", "instrumental"])
async def test_each_variant_is_one_run_with_its_seed_and_becomes_a_take_with_the_licence_and_the_credit(
        tmp_path, monkeypatch, lyrics, language, sent_language):
    rec = tmp_path / "rec"
    fake_env(monkeypatch, rec, "ace_music")
    monkeypatch.setattr(mp_prov, "_DEVICE_CACHE", {"gpu": "Test GPU", "driver": "580.0", "source": "test"})
    without_tools(monkeypatch)
    home = tmp_path / "dpc"
    install_binary(home)
    engine = make_engine(home)
    package = _package(ac.default_models_dir(home), monkeypatch)
    svc = Service(home)
    caps = _caps(engine)
    store = MusicJobStore(home, capabilities=caps)
    store.open()
    params = {"lyrics": lyrics, "style": "slow piano ballad, female vocal", "variants": 2, "duration_s": 10,
              "seed": 7, "engine": js.ENGINE_ACEMUSIC, **({"vocal_language": language} if language else {})}
    job = store.create_job(js.GENERATE_FROM_TEXT, params)
    assert job["state"] == js.QUEUED, job
    qa_asked = []
    runner = _runner(store, engine, svc, home, qa_asked)
    try:
        stubs = _flac_stubs()
        with stubs[0], stubs[1]:
            await runner.run_job(job["id"])
        done = store.get_job(job["id"])
        assert done["state"] == js.REVIEW, done

        [start] = starts(rec)
        [load] = [m for m in start["config"]["models"] if m["id"] == "ace_music"]
        assert (load["family"], load["task"], load["lazy"]) == ("ace_music", "gen", True)
        assert Path(load["path"]) == package
        assert start["config"]["ui_management"] is False and _recorded(rec, "models-load") == []
        runs = _recorded(rec, "tasks-run")
        assert [r["model"] for r in runs] == ["ace_music", "ace_music"]
        expected = {"text": "slow piano ballad, female vocal", "duration_sec": 10.0, "num_inference_steps": 15,
                    "options": {"sampler_mode": "ab3"}}
        if lyrics is not None:
            expected["lyrics"] = lyrics
        if sent_language:
            expected["language"] = sent_language
        assert [r["request"] for r in runs] == [{**expected, "seed": 7}, {**expected, "seed": 8}]
        # QA judges the asked duration as a length (the model ends near it), as for acestep.
        assert [(q["requested_s"], q["length_mode"]) for q in qa_asked] == [(10.0, "exact"), (10.0, "exact")]
        # The bodies were written before they were sent, one per variant.
        assert [p["name"] for p in done["payloads"]] == ["run.v1.request.json", "run.v2.request.json"]

        takes = store.list_takes(job["id"])
        assert [(t["variant"], t["seed"], t["engine"], t["payload"]) for t in takes] == [
            (1, 7, "audio.cpp", "run.v1.request.json"), (2, 8, "audio.cpp", "run.v2.request.json")]
        out_dir = runner.generated_root / job["id"]
        flacs = sorted(out_dir.glob("*.flac"))
        # The engine's audio as it came: 48 kHz stereo, the asked 10 s, the samples telling the seeds apart.
        assert [_wav_in(f) for f in flacs] == [(48000, 2, 480000, b"\x07\x00\x07\x00"),
                                               (48000, 2, 480000, b"\x08\x00\x08\x00")]
        assert not list(out_dir.glob("*.part"))

        records = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(out_dir.glob("*_v[12].json"))]
        for r, seed in zip(records, (7, 8)):
            assert r["engine"] == "audio.cpp" and r["engine_commit"] == "fake0000"
            assert (r["seed"], r["variant_seed"], r["inference_steps"], r["solver"]) == (7, seed, 15, "ab3")
            assert r["caption_sent"] == "slow piano ballad, female vocal" and r["lyrics"] == lyrics
            assert r["vocal_language_sent"] == sent_language and r["instrumental"] is (lyrics is None)
            model = r["models"][0]
            assert model["file"] == "ace-music-v1-flash-q8_0.gguf" and model["licence"] == "ace-music-v1-flash-community"
            assert model["sha256"] == "sha256:" + hashlib.sha256(PACKAGE_BYTES).hexdigest()
            # The file as it came, in its GGUF repository at the pinned revision, and the licence at that revision.
            assert model["source_url"] == (f"https://huggingface.co/audio-cpp/ACE-Music-V1-Flash-GGUF/blob/"
                                           f"{mmf.ACE_MUSIC_REVISION}/ace-music-v1-flash-q8_0.gguf")
            assert model["licence_url"] == mmf.AUDIOCPP_ACE_MUSIC_MODELS.LICENCE["url"]
            assert f"/blob/{mmf.ACE_MUSIC_REVISION}/LICENSE" in model["licence_url"]
            parts = {c["role"]: c for c in r["licence"]["components"]}
            assert parts["engine"]["licence"] == "apache-2.0"
            assert parts["weights"]["licence"] == "ace-music-v1-flash-community"
            assert parts["weights"]["attribution"] == {"text": "ACE Music", "url": "https://acemusic.ai"}
            assert r["licence"]["key"] == "ace-music-v1-flash-community+apache-2.0"
            assert r["licence"]["non_commercial"] is False   # section 4.1: commercial use permitted, with conditions
            assert r["engine_output"]["format"] == "wav" and r["engine_output"]["bits"] == 16
            assert str(tmp_path) not in json.dumps(r) and tmp_path.name not in json.dumps(r)   # names, never paths
        assert engine.busy is False and engine.card_lease.granted   # warm until a contender asks
        assert await engine._yield_card("a contender") == "let_go" and not engine.card_lease.granted
    finally:
        await engine.shutdown()
        await svc.stop_music_library()


@pytest.mark.asyncio
async def test_a_run_the_server_refuses_fails_the_job_with_its_message(tmp_path, monkeypatch):
    rec = tmp_path / "rec"
    fake_env(monkeypatch, rec, "fail_run")
    without_tools(monkeypatch)
    home = tmp_path / "dpc"
    install_binary(home)
    engine = make_engine(home)
    _package(ac.default_models_dir(home), monkeypatch)
    svc = Service(home)
    store = MusicJobStore(home, capabilities=_caps(engine))
    store.open()
    job = store.create_job(js.GENERATE_FROM_TEXT, {"lyrics": None, "style": "ambient", "variants": 1,
                                                   "duration_s": 10, "engine": js.ENGINE_ACEMUSIC})
    runner = _runner(store, engine, svc, home)
    try:
        await runner.run_job(job["id"])
        failed = store.get_job(job["id"])
        assert failed["state"] == js.FAILED and "invalid_request_error" in failed["state_reason"]
        assert store.list_takes(job["id"]) == []
        assert not list((runner.generated_root / job["id"]).glob("*.part"))
    finally:
        await engine.shutdown()
        await svc.stop_music_library()


# -- the capability report ---------------------------------------------------------------------


# The reason names the size, which differs per platform: the engine's own words, pinned in
# test_the_audio_cpp_server_is_downloaded_after_consent_from_dpcs_pinned_build.py.
NO_SERVER = "the server's own reason"


@pytest.mark.parametrize("binary,package,state,why", [
    (True, True, "stopped", None),
    (True, False, "not_installed", "audio.cpp has no ACE Music V1 Flash package (Q8_0); download it with its "
                                   "Download button in the Music Player's engine settings, beside the audio.cpp "
                                   "fields"),
    (False, True, "not_installed", NO_SERVER),
], ids=["server and package", "no package", "no server"])
def test_the_engine_is_offered_only_with_the_server_and_its_package(tmp_path, binary, package, state, why):
    home = tmp_path / "dpc"
    if binary:
        install_binary(home)
    if package:
        _package(ac.default_models_dir(home))
    engine = make_engine(home)
    if why == NO_SERVER:
        why = engine.installed_problem()
        assert why.startswith("audio.cpp is not installed: the person downloads the audio.cpp server")
    caps = _caps(engine)
    report = caps.report()
    entry = report["engines"]["acemusic"]
    assert (entry["state"], entry["available"], entry["id"]) == (state, why is None, "audio.cpp")
    if why:
        assert entry["reason"] == why
    # The report reaches peers. The folder name too: json.dumps escapes a Windows path's backslashes.
    assert str(tmp_path) not in json.dumps(report) and tmp_path.name not in json.dumps(report)
    assert entry["attribution"] == {"text": "ACE Music", "url": "https://acemusic.ai"}
    assert entry["licence_key"] == "ace-music-v1-flash-community+apache-2.0" and entry["non_commercial"] is False
    assert report["default_engine"] == "yue2" and report["configured_default_engine"] == "yue2"
    asked = caps.unsupported_reason(js.GENERATE_FROM_TEXT, {"engine": "acemusic", "lyrics": None, "style": "x"})
    assert asked == why
    # Text to music only: no song job type names it.
    assert all("acemusic" not in engines for engines in report["limits"]["song"]["engines"].values())


def test_a_job_proposed_without_the_package_is_unsupported_with_the_reason(tmp_path):
    home = tmp_path / "dpc"
    install_binary(home)
    store = MusicJobStore(home, capabilities=_caps(make_engine(home)))
    store.open()
    job = store.create_job(js.GENERATE_FROM_TEXT, {"lyrics": None, "style": "ambient", "engine": "acemusic"})
    assert job["state"] == js.UNSUPPORTED and "ACE Music V1 Flash package" in job["state_reason"]


# -- what the engine does not take ---------------------------------------------------------------


@pytest.mark.parametrize("extra,field", [
    ({"backbone": "stock"}, "backbone"), ({"cot": "full"}, "cot"), ({"adapters": []}, "adapters"),
])
def test_yue2_keys_are_refused_on_an_acemusic_job(extra, field):
    with pytest.raises(js.ParamsError) as err:
        js.normalize_params_from_text({"lyrics": None, "style": "x", "engine": "acemusic", **extra})
    assert err.value.field == field and "acemusic takes none of" in err.value.message


@pytest.mark.parametrize("job_type", js.SONG_TYPES)
def test_a_song_job_on_acemusic_is_refused(job_type):
    params = {"caption": "x", "engine": "acemusic", "source_title": "t",
              "source_content_hash": "sha256:" + "a" * 64, "source_duration_s": 30.0, "source_kind": "local"}
    with pytest.raises(js.ParamsError) as err:
        js.normalize_params_song(job_type, params, track_id="trk_1")
    assert err.value.field == "engine" and "acemusic" in err.value.message


def test_the_prompt_is_refused_past_the_models_4096_characters_and_kept_at_them():
    style = "s" * 100
    head = js.acemusic_prompt_chars(style, "")   # "[Instrumental]" stands in for empty lyrics
    fits = "l" * (js.ACEMUSIC_PROMPT_MAX_CHARS - js.acemusic_prompt_chars(style, "x") + 1)
    assert js.acemusic_prompt_chars(style, fits) == 4096 and head < 4096
    js.normalize_params_from_text({"lyrics": fits, "style": style, "engine": "acemusic"})
    with pytest.raises(js.ParamsError) as err:
        js.normalize_params_from_text({"lyrics": fits + "l", "style": style, "engine": "acemusic"})
    assert err.value.field == "lyrics" and "4096" in err.value.message
    # Cyrillic counts by code point, as audio.cpp counts it, not by UTF-8 byte.
    js.normalize_params_from_text({"lyrics": "ж" * len(fits), "style": style, "engine": "acemusic"})


@pytest.mark.parametrize("language,ok", [("ru", True), ("en", True), ("xx", False)])
def test_the_vocal_language_is_taken_as_on_acestep(language, ok):
    params = {"lyrics": "[verse]\nla la", "style": "x", "engine": "acemusic", "vocal_language": language}
    if ok:
        assert js.normalize_params_from_text(params)["vocal_language"] == language
    else:
        with pytest.raises(js.ParamsError):
            js.normalize_params_from_text(params)


@pytest.mark.parametrize("engine,ok", [("acemusic", False), ("acestep", True)])
def test_the_default_engine_setting_never_names_acemusic(tmp_path, monkeypatch, engine, ok):
    from dpc_client_core.settings import Settings
    monkeypatch.setenv("DPC_HOME", str(tmp_path))
    settings = Settings(tmp_path)
    if ok:
        assert settings.set_music_default_engine(engine) == engine
    else:
        with pytest.raises(ValueError, match="yue2, acestep"):
            settings.set_music_default_engine(engine)
        assert settings.get_music_default_engine() == "yue2"


def test_the_agents_approval_card_credits_ace_music():
    from dpc_client_core.dpc_agent.tools import music as agent_music
    about = agent_music._approval_about(js.GENERATE_FROM_TEXT, {"style": "x", "lyrics": None, "variants": 1,
                                                                 "duration_s": 30, "engine": "acemusic"})
    assert "ACE Music V1 Flash on audio.cpp (ACE Music: https://acemusic.ai)" in about
    neighbour = agent_music._approval_about(js.GENERATE_FROM_TEXT, {"style": "x", "lyrics": None, "variants": 1,
                                                                     "duration_s": 30, "engine": "acestep"})
    assert "acemusic.ai" not in neighbour and ", acestep," in neighbour


def test_a_stored_body_with_a_broken_seed_is_refused_before_the_card(tmp_path):
    home = tmp_path / "dpc"
    install_binary(home)
    engine = make_engine(home)
    _package(ac.default_models_dir(home))
    store = MusicJobStore(home, capabilities=_caps(engine))
    store.open()
    job = store.create_job(js.GENERATE_FROM_TEXT, {"lyrics": None, "style": "x", "variants": 1, "duration_s": 10,
                                                   "engine": "acemusic"})
    store.write_payload(job["id"], "run.v1.request.json", b'{"model": "ace_music", "request": {"seed": "7"}}',
                        endpoint="/v1/tasks/run")
    import asyncio
    runner = _runner(store, engine, Service(home), home)
    asyncio.run(runner.run_job(job["id"]))
    refused = store.get_job(job["id"])
    assert refused["state"] == js.UNSUPPORTED and "invalid seed" in refused["state_reason"]
    assert not engine.alive()


def test_store_refuses_nothing_new_for_the_neighbours():
    # The neighbour engines still take what they took.
    assert js.normalize_params_from_text({"lyrics": None, "style": "x", "engine": "yue2", "cot": "off"})["cot"] == "off"
    assert js.normalize_params_from_text({"lyrics": "la", "style": "x", "engine": "acestep",
                                          "vocal_language": "ru"})["vocal_language"] == "ru"
    with pytest.raises(js.ParamsError):
        js.normalize_params_from_text({"lyrics": "la", "style": "x", "engine": "yue2", "vocal_language": "ru"})
    assert MusicJobError  # imported for the store's refusals above


# -- a cancel, the pin, the precision -------------------------------------------------------------


def _job_rig(tmp_path, monkeypatch, modes: str, variants: int = 2, settings=None):
    """A queued ACE Music job, the default package pinned as it is, and its runner."""
    rec = tmp_path / "rec"
    fake_env(monkeypatch, rec, modes)
    monkeypatch.setattr(mp_prov, "_DEVICE_CACHE", {"gpu": "Test GPU", "driver": "580.0", "source": "test"})
    without_tools(monkeypatch)
    home = tmp_path / "dpc"
    install_binary(home)
    engine = make_engine(home, settings)
    _package(ac.default_models_dir(home), monkeypatch)   # before the job: it is proposed only where it runs
    svc = Service(home)
    store = MusicJobStore(home, capabilities=_caps(engine))
    store.open()
    job = store.create_job(js.GENERATE_FROM_TEXT, {"lyrics": None, "style": "ambient", "variants": variants,
                                                   "duration_s": 10, "seed": 7, "engine": js.ENGINE_ACEMUSIC})
    return rec, home, engine, svc, store, job, _runner(store, engine, svc, home)


async def _until(predicate, what: str, rounds: int = 400):
    for _ in range(rounds):
        if predicate():
            return
        await asyncio.sleep(0.025)
    raise AssertionError(what)


@pytest.mark.asyncio
async def test_a_cancel_during_a_run_stops_the_server_at_once_without_an_unload(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_AUDIOCPP_SLOW_S", "3")
    rec, home, engine, svc, store, job, runner = _job_rig(tmp_path, monkeypatch, "ace_music,slow_run")
    try:
        task = asyncio.ensure_future(runner.run_job(job["id"]))
        await _until(lambda: _recorded(rec, "tasks-run"), "the run never reached the server")
        store.cancel_job(job["id"])
        runner.wake()
        await asyncio.wait_for(task, 30)
        assert store.get_job(job["id"])["state"] == js.CANCELLED and store.list_takes(job["id"]) == []
        # The card is free now, not after the dropped render or the idle stop.
        assert not engine.alive() and not engine.card_lease.granted and engine.busy is False
        assert engine._last_exit["why"] == "cancelled"
        assert _recorded(rec, "tasks-unload_all_models") == []   # it would have waited for the dropped run
        assert len(_recorded(rec, "tasks-run")) == 1               # the second variant never ran
        assert not list((runner.generated_root / job["id"]).glob("*.part"))
    finally:
        await engine.shutdown()
        await svc.stop_music_library()


@pytest.mark.asyncio
async def test_a_cancel_while_the_job_waits_for_the_card_has_no_server_to_stop(tmp_path, monkeypatch):
    from tests._card_lease_helpers import BOUND, whisper as whisper_client
    rec, home, engine, svc, store, job, runner = _job_rig(tmp_path, monkeypatch, "ace_music")
    stops = []
    real_stop = engine.stop

    async def noting(why="ui_stop", **kw):
        stops.append(why)
        return await real_stop(why, **kw)
    monkeypatch.setattr(engine, "stop", noting)
    holder = whisper_client(outcome="refused")
    try:
        async with holder.lease.use("dictation", wait_s=BOUND):
            task = asyncio.ensure_future(runner.run_job(job["id"]))
            await asyncio.sleep(0.5)
            assert not task.done() and store.get_job(job["id"])["state"] == js.QUEUED   # in the lease line
            store.cancel_job(job["id"])
            runner.wake()
            await asyncio.wait_for(task, BOUND)
        assert store.get_job(job["id"])["state"] == js.CANCELLED
        assert stops == [] and not engine.alive() and starts(rec) == []
        assert not engine.card_lease.granted
    finally:
        await engine.shutdown()
        await svc.stop_music_library()


@pytest.mark.asyncio
@pytest.mark.parametrize("pinned", [True, False], ids=["the file is the pinned one", "the file differs"])
async def test_a_package_that_differs_from_its_pin_fails_the_job_before_the_start(tmp_path, monkeypatch, pinned):
    rec, home, engine, svc, store, job, runner = _job_rig(tmp_path, monkeypatch, "ace_music", variants=1)
    path = ac.default_models_dir(home) / ac.ACE_MUSIC_PACKAGE
    if not pinned:
        path.write_bytes(b"GGUF same name, other weights")   # the size check alone would take it
    try:
        stubs = _flac_stubs()
        with stubs[0], stubs[1]:
            await runner.run_job(job["id"])
        done = store.get_job(job["id"])
        if pinned:
            assert done["state"] == js.REVIEW and len(starts(rec)) == 1
            return
        assert done["state"] == js.FAILED and starts(rec) == [] and not engine.alive()
        assert done["state_reason"].startswith("the ACE Music V1 Flash package (Q8_0) differs from the one DPC pins")
        assert "download it again with its Download button" in done["state_reason"]
        assert str(tmp_path) not in done["state_reason"] and tmp_path.name not in done["state_reason"]
        assert not engine.card_lease.granted
    finally:
        await engine.shutdown()
        await svc.stop_music_library()


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [True, False], ids=["changed while it waits", "unchanged"])
async def test_the_precision_is_the_one_read_when_the_job_began(tmp_path, monkeypatch, changed):
    from tests._card_lease_helpers import BOUND, whisper as whisper_client
    rec, home, engine, svc, store, job, runner = _job_rig(tmp_path, monkeypatch, "ace_music", variants=1)
    values = {"audiocpp_port": "0"}
    engine._config_source = lambda: ac.read_config(lambda s, k, f=None: values.get(k, f), home)
    q8 = _package(ac.default_models_dir(home), monkeypatch)
    _package(ac.default_models_dir(home), monkeypatch, "f16", b"GGUF ace music f16 stand-in")
    holder = whisper_client(outcome="refused")
    try:
        stubs = _flac_stubs()
        with stubs[0], stubs[1]:
            async with holder.lease.use("dictation", wait_s=BOUND):
                task = asyncio.ensure_future(runner.run_job(job["id"]))
                await asyncio.sleep(0.5)
                assert not task.done()   # waits for the card with the precision it read
                if changed:
                    values["audiocpp_ace_music_precision"] = "f16"
                    assert engine.ace_music_problem() is None   # a capability probe re-reads the settings
                    assert engine.ace_music_precision().precision == "f16"
            holder.lease.release("the dictation ended")   # the card is free: the job goes on
            await asyncio.wait_for(task, 30)
        assert store.get_job(job["id"])["state"] == js.REVIEW
        [start] = starts(rec)
        [load] = [m for m in start["config"]["models"] if m["id"] == "ace_music"]
        assert Path(load["path"]) == q8
        [record] = [json.loads(p.read_text(encoding="utf-8"))
                    for p in (runner.generated_root / job["id"]).glob("*_v1.json")]
        assert record["models"][0]["file"] == "ace-music-v1-flash-q8_0.gguf"
        assert record["models"][0]["source_url"].endswith("/ace-music-v1-flash-q8_0.gguf")
    finally:
        await engine.shutdown()
        await svc.stop_music_library()
