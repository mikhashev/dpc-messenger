"""ACE-STEP-RUNS-ON-ACESTEP-CPP-AND-ITS-AUDIO-CPP-ROUTES-ARE-UNCHECKED, second slice: a `generate_from_text` job on the
engine `acestep` runs ACE-Step 1.5 Turbo on audio.cpp (family `ace_step`, route `text2music`) when the server and the
chosen package are both here, and on acestep.cpp as before when either is not. One rule (`ac.ace_step_audiocpp_problem`)
decides for the runner, the door and the capability report, so the engine a job runs on, the one the report names and the
reason of a refusal agree.

The request is acestep.cpp's own where the fields agree (caption, lyrics with `[Instrumental]` for none, the vocal
language by the same rule, duration, the 8 turbo steps, seed `seed + i` per variant), which is what makes an A/B on one
seed possible; the server is `_fake_audiocpp_server.py`, a real child process (mode `ace_step`).
"""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from dpc_client_core.music import audiocpp as ac
from dpc_client_core.music import job_schemas as js
from dpc_client_core.music import provenance as mp_prov
from dpc_client_core.music.capabilities import EngineStatus, MusicCapabilities
from dpc_client_core.music.jobs import MusicJobStore
from dpc_client_core.music.qa import not_measured_record
from dpc_client_core.music.runner import (
    MusicJobRunner, ace_step_on_audiocpp, build_ace_step_body, build_lm_body, build_synth_body, variant_seed,
)
from tests._acestep_helpers import fake_flac, free_env, install_fake_engine, make_engine as make_cpp_engine
from tests._music_job_commands_helpers import Service, without_tools
from tests.test_a_text_job_on_ace_music_runs_on_audio_cpp_one_request_per_variant import (
    _flac_stubs, _recorded, _wav_in,
)
from tests.test_ace_step_is_an_audio_cpp_package_pinned_registered_and_chosen_by_precision import _package
from tests.test_the_audio_cpp_server_is_started_by_dpc_and_unloads_its_model_when_it_lets_go_of_the_card import (
    fake_env, install_binary, make_engine, starts,
)

RUSSIAN_LYRICS = "[verse]\nТихо падает снег на крыши домов\n\n[chorus]\nИ город спит, и я не сплю с тобой"


def _caps(audio, cpp=None, cpp_state="stopped") -> MusicCapabilities:
    stopped = lambda: EngineStatus(state="stopped", reason="ok", supervised=True)  # noqa: E731
    cpp = cpp if cpp is not None else (lambda: EngineStatus(state=cpp_state, reason="the stand-in's own", supervised=True))
    return MusicCapabilities(engines={js.ENGINE_YUE2: stopped, js.ENGINE_ACESTEP: cpp, ac.KEY: audio},
                             ffmpeg_probe=lambda: True)


def _runner(store, audio, svc, home, cpp=None, qa_asked=None):
    def converter(wav: Path, flac: Path, tags: dict):
        flac.parent.mkdir(parents=True, exist_ok=True)
        flac.write_bytes(b"fLaC" + wav.read_bytes())   # the WAV inside, so a test can read what the engine sent
    engines = {js.ENGINE_YUE2: SimpleNamespace(alive=lambda: False), ac.KEY: audio}
    if cpp is not None:
        engines[js.ENGINE_ACESTEP] = cpp
    return MusicJobRunner(
        store, engines, svc._music, dpc_home=home, converter=converter, engine_poll_s=0.05,
        loudness_meter=lambda _p: {"lufs_i": -14.0, "lra": 4.0, "true_peak_dbtp": -1.5, "measured_by": "test",
                                   "measured_at": "2026-12-20T00:00:00Z"},
        qa_meter=lambda _p, **kw: (qa_asked if qa_asked is not None else []).append(kw) or not_measured_record(
            "test", requested_s=kw.get("requested_s"), length_mode=kw.get("length_mode")))


def _params(**over):
    return {"lyrics": None, "style": "slow piano ballad, female vocal", "variants": 2, "duration_s": 10, "seed": 7,
            "engine": js.ENGINE_ACESTEP, **over}


# -- the rule ----------------------------------------------------------------------------------------------


def _ready(problem=None):
    return SimpleNamespace(ace_step_problem=lambda: problem)


@pytest.mark.parametrize("job_type,params,engine,expected", [
    (js.GENERATE_FROM_TEXT, {"engine": "acestep"}, _ready(), True),
    (js.COVER, {"engine": "acestep"}, _ready(), True),
    ("edit", {"engine": "acestep"}, _ready(), True),
    (js.GENERATE_SIMILAR, {"engine": "acestep"}, _ready(), False),              # not moved: they run on acestep.cpp
    (js.GENERATE_FROM_LYRICS, {"engine": "acestep"}, _ready(), False),
    (js.GENERATE_FROM_TEXT, {"engine": "acestep"}, _ready("no package"), False),
    (js.GENERATE_FROM_TEXT, {"engine": "yue2"}, _ready(), False),               # another engine's job
    (js.GENERATE_FROM_TEXT, {"engine": "acemusic"}, _ready(), False),
    (js.GENERATE_FROM_TEXT, {"engine": "acestep"}, SimpleNamespace(), False),   # a stand-in with no report
    (js.GENERATE_FROM_TEXT, {"engine": "acestep"}, None, False),                # no audio.cpp here
    (js.GENERATE_FROM_TEXT, {"engine": "ace-step-1.5:text2music"}, _ready(), True),   # the old word still means acestep
], ids=["from text", "cover", "edit", "same style", "from lyrics", "no package", "yue2", "acemusic", "no report",
        "no audio.cpp", "legacy word"])
def test_a_job_goes_to_audio_cpp_only_for_its_types_and_only_when_audio_cpp_can(job_type, params, engine, expected):
    assert ace_step_on_audiocpp(job_type, params, engine) is expected


def test_a_failing_report_means_audio_cpp_cannot_and_the_job_stays_on_acestep_cpp():
    def broken():
        raise RuntimeError("stat failed")
    assert ace_step_on_audiocpp(js.GENERATE_FROM_TEXT, {"engine": "acestep"},
                                SimpleNamespace(ace_step_problem=broken)) is False
    assert ac.ace_step_audiocpp_problem(js.GENERATE_FROM_TEXT, SimpleNamespace(ace_step_problem=broken)) == (
        "audio.cpp could not be asked whether ACE-Step can run there")


# -- what is sent -------------------------------------------------------------------------------------------


@pytest.mark.parametrize("lyrics,language,sent_language", [
    (RUSSIAN_LYRICS, "ru", "ru"),           # the person's choice
    (RUSSIAN_LYRICS, None, "ru"),           # read from the lyrics, as acestep.cpp does
    ("[verse]\nla la la\nla la la", None, None),   # Latin text names no language: none is sent, the planner chooses
    (None, None, "unknown"),                # an instrumental: the marker and `unknown`, as acestep.cpp sends it
], ids=["chosen", "read from Cyrillic", "Latin names none", "instrumental"])
def test_the_body_is_acestep_cpps_request_in_audio_cpps_fields(lyrics, language, sent_language):
    params = _params(lyrics=lyrics, **({"vocal_language": language} if language else {}))
    body = json.loads(build_ace_step_body(params, 7))
    assert body["model"] == "ace_step"
    request = body["request"]
    assert request == {"text": params["style"], "lyrics": lyrics if lyrics is not None else "[Instrumental]",
                       "task_route": "text2music", **({"language": sent_language} if sent_language else {}),
                       "duration_sec": 10.0, "seed": 7, "num_inference_steps": 8}
    # The same caption, lyrics, language, duration, steps and seed acestep.cpp is asked: the A/B on one seed.
    lm = json.loads(build_lm_body(params, 7))
    synth = json.loads(build_synth_body(lm, seed=7, batch_size=1))
    assert (request["text"], request["lyrics"], request.get("language")) == (
        lm["caption"], lm["lyrics"], lm.get("vocal_language"))
    assert (request["duration_sec"], request["seed"], request["num_inference_steps"]) == (
        lm["duration"], synth["seed"], synth["inference_steps"])


def test_the_body_sends_nothing_the_engines_own_defaults_decide():
    request = json.loads(build_ace_step_body(_params(lyrics="la"), 1))["request"]
    for field in ("options", "guidance_scale", "shift", "bpm", "keyscale", "timesignature", "audio_codes",
                  "lm_temperature", "lm_guidance_scale", "reference_audio", "enable_thinking", "thinking"):
        assert field not in request


@pytest.mark.parametrize("seed", [0, 1, 2 ** 32 - 2, 2 ** 32 - 1])
def test_a_seed_at_the_ends_of_the_range_stays_in_the_servers_unsigned_32_bit_range(seed):
    for index in range(js.VARIANTS_MAX):
        request = json.loads(build_ace_step_body(_params(), variant_seed(seed, index)))["request"]
        assert 0 <= request["seed"] <= 2 ** 32 - 1


# -- the run -------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("lyrics,sent_language", [(RUSSIAN_LYRICS, "ru"), (None, "unknown")],
                         ids=["sung", "instrumental"])
async def test_each_variant_is_one_run_with_its_seed_and_becomes_a_take_with_the_mit_licence_and_no_credit(
        tmp_path, monkeypatch, lyrics, sent_language):
    rec = tmp_path / "rec"
    fake_env(monkeypatch, rec, "ace_step")
    monkeypatch.setattr(mp_prov, "_DEVICE_CACHE", {"gpu": "Test GPU", "driver": "580.0", "source": "test"})
    without_tools(monkeypatch)
    home = tmp_path / "dpc"
    install_binary(home)
    audio = make_engine(home)
    package = _package(ac.default_models_dir(home), "bf16", monkeypatch)
    svc = Service(home)
    store = MusicJobStore(home, capabilities=_caps(audio))
    store.open()
    job = store.create_job(js.GENERATE_FROM_TEXT, _params(lyrics=lyrics))
    assert job["state"] == js.QUEUED, job
    qa_asked = []
    runner = _runner(store, audio, svc, home, qa_asked=qa_asked)
    try:
        stubs = _flac_stubs()
        with stubs[0], stubs[1]:
            await runner.run_job(job["id"])
        done = store.get_job(job["id"])
        assert done["state"] == js.REVIEW, done

        [start] = starts(rec)
        [load] = [m for m in start["config"]["models"] if m["id"] == "ace_step"]
        assert (load["family"], load["task"], load["lazy"]) == ("ace_step", "gen", True)
        assert Path(load["path"]) == package and start["config"]["ui_management"] is False
        runs = _recorded(rec, "tasks-run")
        assert [r["model"] for r in runs] == ["ace_step", "ace_step"]
        expected = {"text": "slow piano ballad, female vocal", "lyrics": lyrics if lyrics is not None else "[Instrumental]",
                    "task_route": "text2music", "language": sent_language, "duration_sec": 10.0,
                    "num_inference_steps": 8}
        assert [r["request"] for r in runs] == [{**expected, "seed": 7}, {**expected, "seed": 8}]
        assert [(q["requested_s"], q["length_mode"]) for q in qa_asked] == [(10.0, "exact"), (10.0, "exact")]
        assert [p["name"] for p in done["payloads"]] == ["run.v1.request.json", "run.v2.request.json"]

        takes = store.list_takes(job["id"])
        assert [(t["variant"], t["seed"], t["engine"], t["payload"]) for t in takes] == [
            (1, 7, "audio.cpp", "run.v1.request.json"), (2, 8, "audio.cpp", "run.v2.request.json")]
        out_dir = runner.generated_root / job["id"]
        assert [_wav_in(f) for f in sorted(out_dir.glob("*.flac"))] == [
            (48000, 2, 480000, b"\x07\x00\x07\x00"), (48000, 2, 480000, b"\x08\x00\x08\x00")]
        assert not list(out_dir.glob("*.part"))

        records = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(out_dir.glob("*_v[12].json"))]
        for r, seed in zip(records, (7, 8)):
            assert r["engine"] == "audio.cpp" and r["task_type"] == "text2music"
            assert (r["seed"], r["variant_seed"], r["inference_steps"]) == (7, seed, 8)
            assert r["solver"] == "engine_default"                 # the sampler is the engine's own
            assert r["caption_sent"] == "slow piano ballad, female vocal" and r["vocal_language_sent"] == sent_language
            assert r["lyrics"] == (lyrics if lyrics is not None else "[Instrumental]")
            assert r["instrumental"] is (lyrics is None)
            model = r["models"][0]
            assert model["file"] == "ace-step-1.5-turbo-bf16.gguf" and model["licence"] == "mit"
            assert model["source_url"].endswith("/ACE-Step1.5-GGUF/turbo/ace-step-1.5-turbo-bf16.gguf")
            assert "/blob/" in model["source_url"] and "/main/" not in model["source_url"]
            parts = {c["role"]: c for c in r["licence"]["components"]}
            assert parts["engine"]["licence"] == "apache-2.0" and parts["weights"]["licence"] == "mit"
            assert "attribution" not in parts["weights"]            # MIT asks for no credit
            assert r["licence"]["key"] == "apache-2.0+mit" and r["licence"]["non_commercial"] is False
            assert str(tmp_path) not in json.dumps(r) and tmp_path.name not in json.dumps(r)
        # The tags name the model and carry no ACE Music credit.
        assert all("acemusic" not in p.read_text(encoding="utf-8").lower() for p in sorted(out_dir.glob("*_v[12].json")))
        assert audio.busy is False and audio.card_lease.granted
    finally:
        await audio.shutdown()
        await svc.stop_music_library()


@pytest.mark.asyncio
async def test_a_package_that_differs_from_its_pin_fails_the_job_before_the_start(tmp_path, monkeypatch):
    rec = tmp_path / "rec"
    fake_env(monkeypatch, rec, "ace_step")
    without_tools(monkeypatch)
    home = tmp_path / "dpc"
    install_binary(home)
    audio = make_engine(home)
    path = _package(ac.default_models_dir(home), "bf16", monkeypatch)
    path.write_bytes(b"X" * len(path.read_bytes()))            # the same size, other weights: size alone would take it
    svc = Service(home)
    store = MusicJobStore(home, capabilities=_caps(audio))
    store.open()
    job = store.create_job(js.GENERATE_FROM_TEXT, _params(variants=1))
    runner = _runner(store, audio, svc, home)
    try:
        await runner.run_job(job["id"])
        failed = store.get_job(job["id"])
        assert failed["state"] == js.FAILED and starts(rec) == [] and not audio.alive()
        assert failed["state_reason"].startswith("the ACE-Step 1.5 Turbo package (BF16) differs from the one DPC pins")
        assert str(tmp_path) not in failed["state_reason"] and tmp_path.name not in failed["state_reason"]
    finally:
        await audio.shutdown()
        await svc.stop_music_library()


@pytest.mark.asyncio
async def test_a_run_the_server_refuses_fails_the_job_with_its_message_and_names_the_model(tmp_path, monkeypatch):
    fake_env(monkeypatch, tmp_path / "rec", "ace_step,fail_run")
    without_tools(monkeypatch)
    home = tmp_path / "dpc"
    install_binary(home)
    audio = make_engine(home)
    _package(ac.default_models_dir(home), "bf16", monkeypatch)
    svc = Service(home)
    store = MusicJobStore(home, capabilities=_caps(audio))
    store.open()
    job = store.create_job(js.GENERATE_FROM_TEXT, _params(variants=1))
    runner = _runner(store, audio, svc, home)
    try:
        await runner.run_job(job["id"])
        failed = store.get_job(job["id"])
        assert failed["state"] == js.FAILED and "invalid_request_error" in failed["state_reason"]
        assert store.list_takes(job["id"]) == []
    finally:
        await audio.shutdown()
        await svc.stop_music_library()


# -- and where audio.cpp cannot, acestep.cpp runs it as before -----------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("what", ["no package", "no server", "the other precision"])
async def test_without_the_server_or_the_package_the_job_runs_on_acestep_cpp_as_before(tmp_path, monkeypatch, what):
    rec = tmp_path / "rec"
    fake_env(monkeypatch, rec, "ace_step")
    free_env(monkeypatch)
    without_tools(monkeypatch)
    home = tmp_path / "dpc"
    if what != "no server":
        install_binary(home)
    if what == "the other precision":
        _package(ac.default_models_dir(home), "q8_0")           # the chosen precision is bf16
    if what == "no package":
        pass
    install_fake_engine(home)
    audio = make_engine(home)
    cpp = make_cpp_engine(home)
    svc = Service(home)
    store = MusicJobStore(home, capabilities=_caps(audio, cpp.status))
    store.open()
    job = store.create_job(js.GENERATE_FROM_TEXT, _params(lyrics="[verse]\nla la", variants=2, duration_s=30))
    assert job["state"] == js.QUEUED, job
    runner = MusicJobRunner(
        store, {js.ENGINE_YUE2: SimpleNamespace(alive=lambda: False), js.ENGINE_ACESTEP: cpp, ac.KEY: audio},
        svc._music, dpc_home=home, converter=fake_flac, engine_poll_s=0.02,
        loudness_meter=lambda _p: {"lufs_i": -14.0, "lra": 4.0, "true_peak_dbtp": -1.5, "measured_by": "test",
                                   "measured_at": "2026-12-20T00:00:00Z"},
        qa_meter=lambda _p, **kw: not_measured_record("test", requested_s=kw.get("requested_s"),
                                                      length_mode=kw.get("length_mode")))
    try:
        assert await runner.acestep_runs_on_audiocpp(store.get_job(job["id"])) is False
        await runner.run_job(job["id"])
        done = store.get_job(job["id"])
        assert done["state"] == js.REVIEW, done
        assert starts(rec) == [] and not audio.alive()          # audio.cpp was not started
        assert {t["engine"] for t in store.list_takes(job["id"])} == {"acestep.cpp"}
        assert [p["name"] for p in done["payloads"]][:2] == ["lm.request.json", "lm.result.json"]
    finally:
        await cpp.shutdown()
        await audio.shutdown()
        await svc.stop_music_library()


# -- what the capability report and the door say -------------------------------------------------------------------


def _audio_at(tmp_path, monkeypatch, *, binary=True, package=True, precision="bf16"):
    home = tmp_path / "dpc"
    if binary:
        install_binary(home)
    if package:
        _package(ac.default_models_dir(home), precision, monkeypatch)
    return home, make_engine(home)


def test_the_report_names_audio_cpp_for_the_jobs_it_carries_and_acestep_cpp_for_the_rest(tmp_path, monkeypatch):
    _home, audio = _audio_at(tmp_path, monkeypatch)
    caps = _caps(audio)
    report = caps.report()
    entry = report["engines"]["acestep"]
    assert (entry["state"], entry["available"], entry["id"]) == ("stopped", True, "audio.cpp")
    assert "ACE-Step 1.5 Turbo (audio.cpp)" in entry["reason"] and "(BF16)" in entry["reason"]
    runs_on = entry["runs_on_by_job"]
    assert {t: v["engine"] for t, v in runs_on.items()} == {
        "generate_from_text": "audio.cpp", "cover": "audio.cpp", "edit": "audio.cpp",
        "generate_similar": "acestep.cpp", "generate_from_lyrics": "acestep.cpp"}
    assert "acestep.cpp" in runs_on["generate_similar"]["reason"]
    # What the door says follows: the same engine, the same words.
    assert caps.unsupported_reason(js.GENERATE_FROM_TEXT, {"engine": "acestep", "lyrics": None, "style": "x"}) is None
    assert "ACE-Step 1.5 Turbo on audio.cpp, route repaint" in report["actions"]["regenerate_region"]["reason"]
    assert report["actions"]["regenerate_region"]["status"] == "supported"
    cover = report["features"]["cover"]["cover_engines"]["acestep"]
    assert cover["status"] == "supported" and "route cover" in cover["reason"] and "audio.cpp" in cover["reason"]
    # Same style stays on acestep.cpp, whose own state it follows (here a stand-in that is installed).
    same = report["features"]["same_style"]["same_style_engines"]["acestep"]
    assert same["status"] == "supported" and "acestep.cpp" in same["reason"] and "audio.cpp" not in same["reason"]


@pytest.mark.parametrize("binary,package,why_in_reason", [
    (True, False, "has no ACE-Step 1.5 Turbo package (BF16)"),
    (False, True, "audio.cpp is not installed"),
    (False, False, "audio.cpp is not installed"),
], ids=["no package", "no server", "neither"])
def test_where_audio_cpp_cannot_the_report_follows_acestep_cpp_and_names_why_when_that_is_missing_too(
        tmp_path, monkeypatch, binary, package, why_in_reason):
    _home, audio = _audio_at(tmp_path, monkeypatch, binary=binary, package=package)
    caps = _caps(audio)
    entry = caps.report()["engines"]["acestep"]
    assert (entry["state"], entry["id"]) == ("stopped", "acestep.cpp")      # acestep.cpp's own, as before
    assert {v["engine"] for t, v in entry["runs_on_by_job"].items()} == {"acestep.cpp"}
    assert why_in_reason in entry["runs_on_by_job"]["generate_from_text"]["reason"]
    assert str(tmp_path) not in json.dumps(caps.report()) and tmp_path.name not in json.dumps(caps.report())
    # Neither engine here: the reason says both.
    missing = _caps(audio, cpp_state="not_installed")
    entry = missing.report()["engines"]["acestep"]
    assert entry["available"] is False and entry["reason"].startswith("the stand-in's own; audio.cpp: ")
    assert why_in_reason in entry["reason"]
    reason = missing.unsupported_reason(js.GENERATE_FROM_TEXT, {"engine": "acestep", "lyrics": None, "style": "x"})
    assert reason == entry["reason"]


def test_audio_cpp_alone_is_enough_for_what_it_carries_and_not_for_what_stays_on_acestep_cpp(tmp_path, monkeypatch):
    _home, audio = _audio_at(tmp_path, monkeypatch)
    caps = _caps(audio, cpp_state="not_installed")
    report = caps.report()
    entry = report["engines"]["acestep"]
    assert (entry["available"], entry["id"]) == (True, "audio.cpp")
    assert report["job_types"]["generate_from_text"]["status"] == "supported"
    assert report["job_types"]["cover"]["status"] == "supported"
    assert report["actions"]["fix_seam"]["status"] == "supported"
    same = report["features"]["same_style"]["same_style_engines"]["acestep"]
    assert same["status"] == "unsupported" and same["reason"].startswith("acestep.cpp: ")
    # A peer's step runs on acestep.cpp only, which is not here.
    steps = caps.peer_report(["acestep.generate", "acestep.cover", "acestep.repaint"])["steps"]
    assert {s: steps[s]["status"] for s in ("acestep.generate", "acestep.cover", "acestep.repaint")} == {
        "acestep.generate": "unavailable", "acestep.cover": "unavailable", "acestep.repaint": "unavailable"}


def test_the_other_precision_chosen_in_the_setting_makes_the_rule_follow_it(tmp_path, monkeypatch):
    home = tmp_path / "dpc"
    install_binary(home)
    _package(ac.default_models_dir(home), "q8_0", monkeypatch)
    assert _caps(make_engine(home)).report()["engines"]["acestep"]["id"] == "acestep.cpp"
    chosen = make_engine(home, {"audiocpp_ace_step_precision": "q8_0"})
    entry = _caps(chosen).report()["engines"]["acestep"]
    assert entry["id"] == "audio.cpp" and "(Q8_0)" in entry["reason"]


def test_a_single_test_probe_without_audio_cpp_among_the_engines_is_unchanged():
    caps = MusicCapabilities(lambda: EngineStatus(state="stopped", reason="the probe", supervised=True))
    report = caps.report()
    assert report["engines"]["acestep"]["reason"] == "the probe" and "runs_on_by_job" not in report["engines"]["acestep"] and "runs_on" not in report["engines"]["acestep"]
    assert report["actions"]["regenerate_region"]["status"] == "supported"
