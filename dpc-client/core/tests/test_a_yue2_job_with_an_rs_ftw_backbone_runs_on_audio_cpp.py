"""YUE2-RUNS-ON-YUE2-CPP-WHERE-AUDIO-CPP-COULD-RUN-ALL-BUT-SAME-STYLE, first slice (Mike's call, 2026-12-18): a `yue2`
job whose backbone is an RS-FTW 4.6B package (`rs-ftw-4.6b-v2`, `rs-ftw-4.6b`) runs on the audio.cpp server, from
text and from a track's lyrics.

The engine key stays `yue2`; the backbone picks the server. The package is registered as family `yue2`, task `gen`
under `yue2-<backbone>`; each variant is one `POST /v1/tasks/run` with the lyrics, the seed `seed + i`, yue2.cpp's 32
midpoint steps (`num_inference_steps`), and in `options` the style, the cot, the cap as `semantic_max_tokens` (25
codes a second) and `export_semantic`. The score and the codes the run gives back are kept as a payload and go into
the record, which names audio.cpp, the package by file and sha256, and its CC BY-NC-SA 4.0 licence; the take's
genome is its codes under audio.cpp's engine id, and its duration is a cap. An adapter and a
call to another node are refused for RS-FTW at the door (a cover is let through since 2026-12-19, same style since 2026-12-20). The server is `_fake_audiocpp_server.py` (mode `yue2`).
"""

import hashlib
import json
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest

from dpc_client_core.managers import music_model_fetcher as mmf
from dpc_client_core.music import audiocpp as ac
from dpc_client_core.music import job_schemas as js
from dpc_client_core.music import provenance as mp_prov
from dpc_client_core.music.capabilities import EngineStatus, MusicCapabilities
from dpc_client_core.music.jobs import MusicJobStore
from dpc_client_core.music.remote_engine import remote_job_params
from dpc_client_core.music.runner import build_yue2_audiocpp_body, yue2_audiocpp_replay
from tests._music_job_commands_helpers import Service, without_tools
from tests.test_a_text_job_on_ace_music_runs_on_audio_cpp_one_request_per_variant import (
    _flac_stubs, _recorded, _runner, _wav_in,
)
from tests.test_the_audio_cpp_server_is_started_by_dpc_and_unloads_its_model_when_it_lets_go_of_the_card import (
    fake_env, install_binary, make_engine, pin_stand_in, starts,
)

V2, V1 = "rs-ftw-4.6b-v2", "rs-ftw-4.6b"
PACKAGE_BYTES = b"GGUF yue2 rs-ftw stand-in"
RUSSIAN_LYRICS = "[verse]\nТихо падает снег на крыши домов\n\n[chorus]\nИ город спит, и я не сплю с тобой"


def _package(models_dir: Path, monkeypatch=None, backbone: str = V2, precision: str = "q8_0",
             data: bytes = PACKAGE_BYTES) -> Path:
    """The backbone's package at `precision`; with `monkeypatch`, pinned as it is, so a job's sha256 check passes."""
    path = models_dir / ac.YUE2_PRECISIONS[backbone][precision].package
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if monkeypatch is not None:
        pin_stand_in(monkeypatch, path, "yue2", precision, backbone)
    return path


def _caps(engine, yue2_state: str = "stopped") -> MusicCapabilities:
    yue2 = lambda: EngineStatus(state=yue2_state, reason=f"yue2.cpp {yue2_state}", supervised=True)  # noqa: E731
    stopped = lambda: EngineStatus(state="stopped", reason="ok", supervised=True)  # noqa: E731
    return MusicCapabilities(engines={js.ENGINE_YUE2: yue2, js.ENGINE_ACESTEP: stopped, ac.KEY: engine},
                             ffmpeg_probe=lambda: True)


def _rig(tmp_path, monkeypatch, modes="yue2", backbone=V2, settings=None):
    rec = tmp_path / "rec"
    fake_env(monkeypatch, rec, modes)
    monkeypatch.setattr(mp_prov, "_DEVICE_CACHE", {"gpu": "Test GPU", "driver": "580.0", "source": "test"})
    without_tools(monkeypatch)
    home = tmp_path / "dpc"
    install_binary(home)
    engine = make_engine(home, settings)
    package = _package(ac.default_models_dir(home), monkeypatch, backbone)
    svc = Service(home)
    store = MusicJobStore(home, capabilities=_caps(engine))
    store.open()
    return rec, home, engine, package, svc, store


# -- the run -----------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("backbone,lyrics,cot", [
    (V2, RUSSIAN_LYRICS, None),       # sung, the default cot
    (V2, None, "off"),                # an instrumental: empty lyrics, the model composes; another cot
    (V1, RUSSIAN_LYRICS, "melody"),   # the other package
], ids=["v2 sung", "v2 instrumental, cot off", "v1 sung, cot melody"])
async def test_each_variant_is_one_run_on_audio_cpp_and_its_codes_go_into_the_record(
        tmp_path, monkeypatch, backbone, lyrics, cot):
    rec, home, engine, package, svc, store = _rig(tmp_path, monkeypatch, backbone=backbone)
    params = {"lyrics": lyrics, "style": "slow piano ballad, female vocal", "variants": 2, "duration_s": 30,
              "seed": 7, "engine": js.ENGINE_YUE2, "backbone": backbone, **({"cot": cot} if cot else {})}
    job = store.create_job(js.GENERATE_FROM_TEXT, params)
    assert job["state"] == js.QUEUED, job
    assert job.get("engine_choice") is None   # no instrumental adapter rule on audio.cpp
    qa_asked = []
    runner = _runner(store, engine, svc, home, qa_asked)
    try:
        stubs = _flac_stubs()
        with stubs[0], stubs[1]:
            await runner.run_job(job["id"])
        done = store.get_job(job["id"])
        assert done["state"] == js.REVIEW, done.get("state_reason")

        [start] = starts(rec)
        [reg] = [m for m in start["config"]["models"] if m["family"] == "yue2"]
        assert (reg["id"], reg["task"], reg["lazy"], Path(reg["path"])) == (f"yue2-{backbone}", "gen", True, package)
        runs = _recorded(rec, "tasks-run")
        assert [r["model"] for r in runs] == [f"yue2-{backbone}"] * 2
        options = {"style": "slow piano ballad, female vocal", "cot": cot or "full", "semantic_max_tokens": 750,
                   "export_semantic": True}
        expected = {"lyrics": lyrics or "", "num_inference_steps": 32, "options": options}
        assert [r["request"] for r in runs] == [{**expected, "seed": 7}, {**expected, "seed": 8}]
        # YuE2 ends the song itself: the duration is a cap, as on yue2.cpp.
        assert [(q["requested_s"], q["length_mode"]) for q in qa_asked] == [(30.0, "cap"), (30.0, "cap")]
        assert [p["name"] for p in done["payloads"]] == ["run.v1.request.json", "run.v2.request.json",
                                                          "run.v1.result.json", "run.v2.result.json"]
        replay = json.loads(store.read_payload(job["id"], "run.v1.result.json"))
        assert replay["semantic_frames"] == 750 and replay["semantic_truncated"] is True
        assert replay["semantic_tokens"].split(",")[:2] == ["7", "8"] and replay["abc"].startswith("X:1")

        takes = store.list_takes(job["id"])
        assert [(t["variant"], t["seed"], t["engine"], t["payload"]) for t in takes] == [
            (1, 7, "audio.cpp", "run.v1.request.json"), (2, 8, "audio.cpp", "run.v2.request.json")]
        out_dir = runner.generated_root / job["id"]
        assert [_wav_in(f)[:3] for f in sorted(out_dir.glob("*.flac"))] == [(48000, 2, 30 * 48000)] * 2
        assert not list(out_dir.glob("*.part"))

        records = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(out_dir.glob("*_v[12].json"))]
        genomes = set()
        for r, seed in zip(records, (7, 8)):
            assert r["engine"] == "audio.cpp" and r["backbone"] == backbone and r["adapters"] == []
            assert (r["seed"], r["variant_seed"], r["inference_steps"], r["cot"]) == (7, seed, 32, cot or "full")
            assert r["caption_sent"] == "slow piano ballad, female vocal" and r["lyrics"] == (lyrics or "")
            assert r["instrumental"] is (lyrics is None)
            assert r["semantic_tokens_count"] == 750 and r["score_abc"].startswith("X:1")
            assert r["genome_basis"] == "semantic_tokens" and r["genome_sha256"] != "not_stored"
            genomes.add(r["genome_sha256"])
            model = r["models"][0]
            assert model["file"] == ac.YUE2_PRECISIONS[backbone]["q8_0"].package.name
            assert model["sha256"] == "sha256:" + hashlib.sha256(PACKAGE_BYTES).hexdigest()
            assert model["source_url"] == (f"https://huggingface.co/audio-cpp/Yue2-3B-GGUF/blob/"
                                           f"{mmf.YUE2_GGUF_REVISION}/{backbone}/{model['file']}")
            assert model["licence_url"].endswith("/LICENSE") and "goldhub/YuE2-RS-FTW-4.6B" in model["licence_url"]
            assert r["licence"]["key"] == "apache-2.0+cc-by-nc-sa-4.0" and r["licence"]["non_commercial"] is True
            assert r["engine_output"]["format"] == "wav" and r["engine_output"]["bits"] == 16
            assert str(tmp_path) not in json.dumps(r) and tmp_path.name not in json.dumps(r)
        assert len(genomes) == 2   # two seeds, two songs
    finally:
        await engine.shutdown()
        await svc.stop_music_library()


@pytest.mark.asyncio
async def test_a_package_that_differs_from_its_pin_fails_the_job_before_the_start(tmp_path, monkeypatch):
    rec, home, engine, package, svc, store = _rig(tmp_path, monkeypatch)
    package.write_bytes(b"GGUF same name, other weights")
    job = store.create_job(js.GENERATE_FROM_TEXT, {"lyrics": None, "style": "ambient", "variants": 1, "duration_s": 30,
                                                   "engine": "yue2", "backbone": V2})
    runner = _runner(store, engine, svc, home)
    try:
        await runner.run_job(job["id"])
        done = store.get_job(job["id"])
        assert done["state"] == js.FAILED and starts(rec) == [] and not engine.alive()
        assert done["state_reason"].startswith("the YuE2 RS-FTW 4.6B v2 package (Q8_0) differs from the one DPC pins")
        assert tmp_path.name not in done["state_reason"]
    finally:
        await engine.shutdown()
        await svc.stop_music_library()


@pytest.mark.asyncio
@pytest.mark.parametrize("precision", ["bf16", "BF16"], ids=["as written", "case ignored"])
async def test_the_precision_setting_picks_the_package(tmp_path, monkeypatch, precision):
    rec, home, engine, _q8, svc, store = _rig(tmp_path, monkeypatch, settings={"audiocpp_yue2_precision": precision})
    bf16 = _package(ac.default_models_dir(home), monkeypatch, V2, "bf16", b"GGUF yue2 bf16 stand-in")
    job = store.create_job(js.GENERATE_FROM_TEXT, {"lyrics": None, "style": "ambient", "variants": 1, "duration_s": 30,
                                                   "engine": "yue2", "backbone": V2})
    runner = _runner(store, engine, svc, home)
    try:
        stubs = _flac_stubs()
        with stubs[0], stubs[1]:
            await runner.run_job(job["id"])
        assert store.get_job(job["id"])["state"] == js.REVIEW
        [start] = starts(rec)
        [reg] = [m for m in start["config"]["models"] if m["id"] == "yue2-" + V2]
        assert Path(reg["path"]) == bf16
    finally:
        await engine.shutdown()
        await svc.stop_music_library()


# -- from a track's lyrics -----------------------------------------------------------------------


def _write_wav(path: Path, seconds: float = 2.0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(48000)
        w.writeframes(b"\x00\x00" * 2 * int(seconds * 48000))
    return path


@pytest.mark.asyncio
async def test_a_song_from_a_tracks_lyrics_runs_on_audio_cpp_with_the_lines(tmp_path, monkeypatch):
    from dpc_client_core.music.identity import MediaTools
    from dpc_client_core.music.library import MusicLibrary
    rec, home, engine, package, svc, store = _rig(tmp_path, monkeypatch)
    library = MusicLibrary(home, tools=MediaTools(ffmpeg=None, ffprobe=None), save_delay_s=0.01)
    await library.open()
    runner = _runner(store, engine, svc, home)

    async def the_library():
        return library
    runner._library = the_library
    try:
        entry = await library.register_generated(str(_write_wav(home / "music" / "Night Drive.wav")),
                                                 job_id="job_" + "1" * 16,
                                                 lineage={"relation": "song_from_own_text", "variant": 1})
        source = {"kind": "local", "content_hash": entry["content_hash"], "duration_s": 2.0, "title": "Night Drive"}
        lines = ["[verse]", "night drive, city lights", "[chorus]", "we never stop"]
        job = store.create_job(js.GENERATE_FROM_LYRICS, {"caption": "folk", "lyrics": lines, "engine": "yue2",
                                                          "backbone": V2, "variants": 1, "duration_s": 30, "seed": 5},
                               track_id=entry["id"], base_version_id="ver_0123456789abcdef", source=source)
        assert job["state"] == js.QUEUED, job.get("state_reason")
        stubs = _flac_stubs()
        with stubs[0], stubs[1]:
            await runner.run_job(job["id"])
        done = store.get_job(job["id"])
        assert done["state"] == js.REVIEW, done.get("state_reason")
        [run] = _recorded(rec, "tasks-run")
        assert run["model"] == "yue2-" + V2 and run["request"]["lyrics"] == "\n".join(lines)
        assert run["request"]["options"]["style"] == "folk" and run["request"]["seed"] == 5
        [take] = store.list_takes(job["id"])
        assert take["engine"] == "audio.cpp" and take["title"] == "From the lyrics of Night Drive (v1)"
    finally:
        await engine.shutdown()
        await library.stop()
        await svc.stop_music_library()


# -- the door ----------------------------------------------------------------------------------


@pytest.mark.parametrize("backbone", [V2, V1])
def test_same_style_on_rs_ftw_is_let_through_the_door_with_the_cot_off_only(backbone):
    # Same style runs on audio.cpp since 2026-12-20 (`test_a_same_style_song_runs_on_audio_cpp_...`), as a cover has
    # since 2026-12-19 (`test_a_yue2_cover_runs_on_audio_cpp_when_sheetsage2_...`).
    params = {"caption": "x", "engine": "yue2", "backbone": backbone, "source_title": "t", "lyrics_mode": "none",
              "source_content_hash": "sha256:" + "a" * 64, "source_duration_s": 60.0, "source_kind": "local"}
    out = js.normalize_params_song(js.GENERATE_SIMILAR, params, track_id="trk_1")
    assert out["backbone"] == backbone and out["cot"] == "off"
    for bad in ({"cot": "full"}, {"adapters": [{"name": "voice"}]}):     # the neighbours keep their refusals
        with pytest.raises(js.ParamsError) as err:
            js.normalize_params_song(js.GENERATE_SIMILAR, {**params, **bad}, track_id="trk_1")
        assert err.value.field in ("cot", "adapters")


@pytest.mark.parametrize("backbone,adapters,ok", [
    (V2, [], True), (V1, [], True),
    (V2, [{"name": "voice", "music": 0.4, "sound": 0.3}], False),
    ("stock", [{"name": "voice", "music": 0.4, "sound": 0.3}], True),   # the neighbour keeps its adapters
])
def test_an_adapter_is_refused_on_rs_ftw_only(backbone, adapters, ok):
    params = {"lyrics": "la", "style": "x", "engine": "yue2", "backbone": backbone, "adapters": adapters}
    if ok:
        assert js.normalize_params_from_text(params)["backbone"] == backbone
    else:
        with pytest.raises(js.ParamsError) as err:
            js.normalize_params_from_text(params)
        assert err.value.field == "adapters" and "takes no adapter" in err.value.message


@pytest.mark.parametrize("backbone,refused", [(V2, True), ("stock", False)])
def test_another_node_is_not_asked_to_run_rs_ftw(backbone, refused):
    report = {"name": "studio", "steps": {"yue2.synth": {"status": "shared"}}, "adapters": []}
    _out, _choice, why = remote_job_params({"engine": "yue2", "backbone": backbone, "lyrics": "la", "style": "x"},
                                           report, "dpc-node-" + "a" * 32, at="2026-12-18T00:00:00Z")
    assert (why is not None and "runs on audio.cpp" in why) if refused else why is None


@pytest.mark.parametrize("backbone", ["rs-ftw-4.6b-v2", "rs-ftw-4.6b"])
def test_yue2_cpp_is_never_started_with_an_rs_ftw_backbone(backbone):
    assert backbone in js.YUE2_BACKBONES and backbone not in js.YUE2_CPP_BACKBONES


# -- the capability report -------------------------------------------------------------------------


@pytest.mark.parametrize("yue2_state,package,available,engine_id", [
    ("stopped", True, True, "acestep.cpp"),         # yue2.cpp answers for YuE2 as before (the probe's default id)
    ("not_installed", True, True, "audio.cpp"),     # only audio.cpp: YuE2 runs there with RS-FTW
    ("not_installed", False, False, "acestep.cpp"),  # neither: yue2.cpp's own reason
], ids=["yue2.cpp here", "only audio.cpp", "neither"])
def test_yue2_is_offered_on_audio_cpp_when_yue2_cpp_is_missing(tmp_path, yue2_state, package, available, engine_id):
    home = tmp_path / "dpc"
    install_binary(home)
    if package:
        _package(ac.default_models_dir(home))
    caps = _caps(make_engine(home), yue2_state)
    report = caps.report()
    entry = report["engines"]["yue2"]
    assert (entry["available"], entry["id"]) == (available, engine_id)
    backbones = entry["backbones"]
    assert backbones[V2]["present"] is package and backbones[V2]["runtime"] == "audio.cpp"
    assert backbones[V1]["present"] is False and "no YuE2 RS-FTW 4.6B package (Q8_0)" in backbones[V1]["reason"]
    assert str(tmp_path) not in json.dumps(report) and tmp_path.name not in json.dumps(report)
    # The peer steps run on yue2.cpp alone: audio.cpp does not make them shared.
    peer = caps.peer_report(["yue2.synth"])
    assert peer["steps"]["yue2.synth"]["status"] == ("shared" if yue2_state == "stopped" else "unavailable")
    if available:
        with pytest.raises(js.ParamsError) as err:
            caps.check_params(js.GENERATE_FROM_TEXT, js.normalize_params_from_text(
                {"lyrics": "la", "style": "x", "engine": "yue2", "backbone": V1}))
        assert err.value.field == "backbone"


def test_the_packages_list_names_each_rs_ftw_package_with_its_precisions(tmp_path, monkeypatch):
    home = tmp_path / "dpc"
    install_binary(home)
    _package(ac.default_models_dir(home), monkeypatch)   # pinned as written: present means the pinned size too
    packages = {(p["family"], p["backbone"]): p for p in make_engine(home).packages()}
    v2 = packages[("yue2", V2)]
    assert (v2["setting"], v2["precision"], v2["present"], v2["offered"]) == ("audiocpp_yue2_precision", "q8_0",
                                                                             True, True)
    assert v2["download_name"] == "audiocpp-yue2-rs-ftw-4.6b-v2-models" and v2["install_key"] == "yue2-rs-ftw-4.6b-v2"
    assert [p["precision"] for p in v2["precisions"]] == ["q8_0", "bf16"]
    assert v2["licence"]["key"] == "cc-by-nc-sa-4.0"
    assert packages[("yue2", V1)]["present"] is False
    assert packages[("ace_music", None)]["setting"] == "audiocpp_ace_music_precision"   # the neighbours stay


def test_a_precision_no_package_offers_falls_back_and_is_logged(tmp_path, caplog):
    config = ac.read_config(lambda s, k, f=None: {"audiocpp_yue2_precision": "q4_0"}.get(k, f), tmp_path)
    assert config.yue2_precision == "q8_0" and "audiocpp_yue2_precision" in caplog.text


# -- the fetcher -----------------------------------------------------------------------------------


def test_each_rs_ftw_package_is_pinned_and_downloads_the_chosen_precision(tmp_path):
    v2 = mmf.for_package("yue2", V2)
    assert v2 is mmf.for_engine("yue2-rs-ftw-4.6b-v2") and mmf.for_package("yue2", V1).BACKBONE == V1
    assert v2.PRECISIONS["q8_0"].sha256 == "e4091c44e0483d77e9925ddbbedfaff0cff9393a5600c116eeba7186341fc4e0"
    assert v2.files({"precision": "bf16"})[0].target == "Yue2-3B-GGUF/rs-ftw-4.6b-v2/yue2-rs-ftw-4.6b-v2-bf16.gguf"
    assert v2.files({})[0].role == "q8_0"
    assert "another precision in the engine settings" in v2.purpose_of({"precision": "q8_0"})
    assert "6.34 GiB" in v2.purpose_of({"precision": "q8_0"}) and "unmeasured" in v2.purpose_of({"precision": "bf16"})
    settings = SimpleNamespace(dpc_home_dir=str(tmp_path),
                               get=lambda s, k, f=None: {"audiocpp_yue2_precision": "bf16"}.get(k, f))
    assert v2.download_config(settings)["precision"] == "bf16"
    with pytest.raises(KeyError):
        mmf.for_package("yue2")   # a YuE2 package needs its backbone


# -- the pieces --------------------------------------------------------------------------------


@pytest.mark.parametrize("take,params,cap", [
    ({"engine": "yue2.cpp"}, {"engine": "yue2"}, True),
    ({"engine": "audio.cpp"}, {"engine": "yue2"}, True),
    ({"engine": "audio.cpp"}, {"engine": "acemusic"}, False),   # ACE Music makes the length asked for
    ({}, {"engine": "yue2"}, False),                            # a take that names no engine
    ({"engine": "acestep.cpp"}, {"engine": "acestep"}, False),
])
def test_the_duration_is_a_cap_for_yue2_on_either_server(take, params, cap):
    assert js.duration_is_cap(take, params) is cap


@pytest.mark.parametrize("duration,tokens", [(30, 750), (30.2, 755), (31, 775), (360, 9000)])
def test_the_cap_is_sent_as_codes_at_25_a_second(duration, tokens):
    body = json.loads(build_yue2_audiocpp_body({"lyrics": None, "style": "x", "duration_s": duration,
                                                "backbone": V2, "cot": "full"}, 3))
    assert body["model"] == "yue2-" + V2 and body["request"]["options"]["semantic_max_tokens"] == tokens


def _b64(text: str) -> str:
    import base64
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


@pytest.mark.parametrize("result,tokens,abc,frames", [
    # audio.cpp sends an artifact's bytes as Base64 (the live run of 2026-12-18 found raw text was assumed)
    ({"artifacts": [{"id": "semantic", "payload": _b64("[1, 2, 3]"), "meta": {"truncated": "false"}},
                    {"id": "score", "payload": _b64("X:1")}]}, "1,2,3", "X:1", 3),
    ({"artifacts": [{"id": "semantic", "payload": "data:application/json;base64," + _b64("[4]")}]}, "4", "", 1),
    ({"artifacts": [{"id": "semantic", "payload": "[1, 2, 3]"}, {"id": "score", "payload": "X:1\nK:C"}]}, "", "", 0),
    ({"artifacts": [{"id": "semantic", "payload": _b64("not json")}]}, "", "", 0),
    ({"artifacts": [{"id": "semantic", "payload": _b64("[1, true]")}]}, "", "", 0),
    ({}, "", "", 0),
], ids=["base64", "data uri", "raw text is not base64", "not json", "not codes", "no artifacts"])
def test_the_replay_reads_the_runs_artifacts_and_skips_what_is_broken(result, tokens, abc, frames):
    replay = yue2_audiocpp_replay(result)
    assert (replay["semantic_tokens"], replay["abc"], replay["semantic_frames"]) == (tokens, abc, frames)
