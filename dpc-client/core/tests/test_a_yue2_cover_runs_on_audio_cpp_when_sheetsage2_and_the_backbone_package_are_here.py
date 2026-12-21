"""A YuE2 cover runs on audio.cpp when audio.cpp can run both its steps (Mike's call, team chat 783 and 791,
2026-12-19): the score comes from SheetSage2 on audio.cpp (`POST /v1/tasks/run`, the levelled mono source at 48 kHz),
then YuE2 on audio.cpp sings from that score (`options.abc`, `semantic_min_tokens` at the source's own frame count,
`semantic_max_tokens` at the cap yue2.cpp's request gives), both on one start of the server under the job's one lease.
When audio.cpp cannot (no SheetSage2 package, no YuE2 package for the backbone, an adapter) a stock cover stays on
yue2.cpp, if yue2.cpp can transcribe. One rule decides at the door, in `check_params` and in the runner, for the
backbone the job names (`MusicCapabilities._cover_problem`). Same style on RS-FTW is let through since 2026-12-20.
"""

import itertools
import json
import math
from types import SimpleNamespace

import pytest

from dpc_client_core.music import audiocpp as ac
from dpc_client_core.music import job_schemas as js
from dpc_client_core.music import provenance as mp_prov
from dpc_client_core.music import similar
from dpc_client_core.music.capabilities import EngineStatus, MusicCapabilities
from dpc_client_core.music.jobs import MusicJobStore
from dpc_client_core.music.runner import build_yue2_audiocpp_body, yue2_on_audiocpp
from tests._music_job_commands_helpers import Service, without_tools
from tests.test_a_song_from_a_library_track_is_a_cover_a_same_style_song_or_a_song_from_its_lyrics import (
    fake_decoder, sidecar_of, write_base,
)
from tests.test_a_stock_yue2_job_runs_on_audio_cpp_when_its_3b_package_is_here import _stock_package
from tests.test_a_text_job_on_ace_music_runs_on_audio_cpp_one_request_per_variant import (
    _flac_stubs, _recorded, _runner,
)
from tests.test_a_yue2_job_with_an_rs_ftw_backbone_runs_on_audio_cpp import V2, _caps, _package
from tests.test_the_audio_cpp_server_is_started_by_dpc_and_unloads_its_model_when_it_lets_go_of_the_card import (
    fake_env, install_binary, make_engine, pin_stand_in, starts,
)

STOCK = ac.YUE2_STOCK
LINES = ["[verse]", "night drive, city lights", "[chorus]", "we never stop"]
VERSION = "ver_0123456789abcdef"
SOURCE_S = 6.0
SCORE_FIRST_LINES = ["X:1", "T:", "M:4/4"]


# -- where a cover runs ------------------------------------------------------------------------


def _ready(yue2_problem=None, sheetsage2_problem=None):
    return SimpleNamespace(yue2_problem=lambda backbone: yue2_problem if backbone == STOCK else "not this one",
                           sheetsage2_problem=lambda: sheetsage2_problem)


@pytest.mark.parametrize("job_type,params,engine,expected", [
    (js.COVER, {"engine": "yue2", "backbone": STOCK}, _ready(), True),
    (js.COVER, {"engine": "yue2"}, _ready(), True),                                           # the default backbone
    (js.COVER, {"engine": "yue2", "backbone": STOCK}, _ready(sheetsage2_problem="no package"), False),
    (js.COVER, {"engine": "yue2", "backbone": STOCK}, _ready(yue2_problem="no package"), False),
    (js.COVER, {"engine": "yue2", "backbone": STOCK, "adapters": [{"name": "voice", "music": 0.4, "sound": 0.3}]},
     _ready(), True),
    (js.COVER, {"engine": "yue2", "backbone": STOCK, "adapters": [{"name": "a"}, {"name": "b"}]},
     _ready(), False),
    (js.COVER, {"engine": "yue2", "backbone": STOCK}, SimpleNamespace(yue2_problem=lambda b: None), False),  # no report
    (js.COVER, {"engine": "yue2", "backbone": STOCK}, None, False),                           # no audio.cpp here
    (js.COVER, {"engine": "yue2", "backbone": V2}, _ready(), True),                           # only audio.cpp has it
    (js.COVER, {"engine": "acestep"}, _ready(), False),
    (js.GENERATE_SIMILAR, {"engine": "yue2", "backbone": STOCK}, _ready(), False),
    (js.GENERATE_FROM_LYRICS, {"engine": "yue2", "backbone": STOCK}, _ready(sheetsage2_problem="no package"), True),
], ids=["stock cover", "default backbone", "no SheetSage2 package", "no 3B package", "one adapter", "two adapters",
        "no report", "no audio.cpp", "rs-ftw cover", "acestep", "same style", "from lyrics needs no SheetSage2"])
def test_a_cover_goes_to_audio_cpp_only_when_both_its_packages_are_here(job_type, params, engine, expected):
    assert yue2_on_audiocpp(job_type, params, engine) is expected


def _cover_params(**extra):
    return {"caption": "x", "engine": "yue2", "lyrics": ["la"], "source_title": "t", "source_kind": "local",
            "source_content_hash": "sha256:" + "a" * 64, "source_duration_s": 30.0, **extra}


@pytest.mark.parametrize("backbone", [V2, "rs-ftw-4.6b", STOCK])
def test_a_cover_and_a_same_style_song_are_let_through_the_door_for_every_backbone(backbone):
    out = js.normalize_params_song(js.COVER, _cover_params(backbone=backbone), track_id="trk_1")
    assert out["backbone"] == backbone and out["cot"] == "melody"
    same = {k: v for k, v in _cover_params(backbone=backbone).items() if k != "lyrics"}
    again = js.normalize_params_song(js.GENERATE_SIMILAR, {**same, "lyrics_mode": "none"}, track_id="trk_1")
    assert again["backbone"] == backbone and again["cot"] == "off"      # same style on audio.cpp since 2026-12-20


# -- the length --------------------------------------------------------------------------------


@pytest.mark.parametrize("source_s", [6.0, 6.04, 121.319, 358.0, 359.5, 400.0])
def test_the_token_floor_and_cap_are_what_yue2_cpps_request_gives(source_s):
    floor, cap = similar.yue2_cover_tokens(source_s)
    sent = similar.yue2_cover_length(source_s)
    assert floor == sent["semantic_sampling"]["min_tokens"] == math.ceil(source_s * 25)
    assert cap == js.yue2_semantic_budget(sent) and cap >= floor


def test_a_short_source_caps_at_its_seconds_and_one_more_and_a_long_one_goes_past_9000_as_yue2_cpp_does():
    assert similar.yue2_cover_tokens(6.0) == (150, 175)
    assert similar.yue2_cover_tokens(358.0) == (8950, 8975)
    floor, cap = similar.yue2_cover_tokens(400.0)
    assert (floor, cap) == (10000, 10025) and cap > 9000
    body = json.loads(build_yue2_audiocpp_body(
        {"style": "x", "lyrics": "la", "backbone": STOCK, "cot": "melody", "duration_s": 400.0}, 1, abc="X:1\nK:C\n",
        min_tokens=floor, max_tokens=cap))
    assert body["request"]["options"] == {"style": "x", "cot": "melody", "semantic_max_tokens": 10025,
                                          "export_semantic": True, "abc": "X:1\nK:C\n", "semantic_min_tokens": 10000}


def test_a_from_text_body_carries_no_score_and_no_floor():
    options = json.loads(build_yue2_audiocpp_body(
        {"style": "x", "lyrics": "la", "backbone": STOCK, "cot": "full", "duration_s": 30}, 1))["request"]["options"]
    assert set(options) == {"style", "cot", "semantic_max_tokens", "export_semantic"}


# -- what the capability report says -----------------------------------------------------------


def _engine_at(tmp_path, monkeypatch, sheetsage2=True, stock=True, rs_ftw=False, pinned=True):
    home = tmp_path / "dpc"
    install_binary(home)
    engine = make_engine(home)
    models_dir = ac.default_models_dir(home)
    if stock:
        _stock_package(models_dir, monkeypatch if pinned else None)
    if rs_ftw:
        _package(models_dir, monkeypatch, V2)
    if sheetsage2:
        path = models_dir / ac.SHEETSAGE2_PACKAGE
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"GGUF sheetsage2 stand-in")
        pin_stand_in(monkeypatch, path, "sheetsage2", ac.SHEETSAGE2_PRECISION)
    return home, engine


def _yue2_cpp(kind, files=None, reason=None):
    """yue2.cpp as a stand-in: not installed, installed with its transcriber, or installed without it (the engine's
    own refusal names a folder on this machine). `files` names the backbone files it holds (`form_info`, as the real
    engine says it); None is a stand-in that does not report them."""
    state = "not_installed" if kind == "absent" else "stopped"
    problem = None if kind != "no transcriber" else (
        "the SheetSage2 transcriber is missing in C:\\Users\\<user>\\models (looked for sheetsage2.gguf)")
    own = SimpleNamespace(status=lambda: EngineStatus(state=state, reason=reason or f"yue2.cpp {state}", supervised=True),
                          transcriber_problem=lambda: problem)
    if files is not None:
        own.form_info = lambda: {"backbones": {b: {"present": b in files, "file": b + ".gguf",
                                                   "reason": None if b in files else f"C:/Users/<user>/models/{b}.gguf does not exist"}
                                               for b in js.YUE2_CPP_BACKBONES}}
    return own


def _caps_with(engine, cpp, files=None, reason=None):
    stopped = lambda: EngineStatus(state="stopped", reason="ok", supervised=True)  # noqa: E731
    return MusicCapabilities(engines={js.ENGINE_YUE2: _yue2_cpp(cpp, files, reason), js.ENGINE_ACESTEP: stopped,
                                      ac.KEY: engine}, ffmpeg_probe=lambda: True)


TABLE = list(itertools.product(("absent", "no transcriber", "with transcriber"), (True, False), (True, False),
                               (True, False)))


@pytest.mark.parametrize("cpp,sheetsage2,stock,rs_ftw", TABLE,
                         ids=[f"cpp {c}, sheet {int(a)}, 3b {int(b)}, rs {int(d)}" for c, a, b, d in TABLE])
def test_one_rule_decides_a_cover_at_the_door_in_check_params_and_in_the_runner(
        tmp_path, monkeypatch, cpp, sheetsage2, stock, rs_ftw):
    _home, engine = _engine_at(tmp_path, monkeypatch, sheetsage2, stock, rs_ftw)
    caps = _caps_with(engine, cpp)
    for backbone, on_audio in ((STOCK, sheetsage2 and stock), (V2, sheetsage2 and rs_ftw)):
        params = {"engine": "yue2", "backbone": backbone}
        # A stock cover is also supported by yue2.cpp alone when it can transcribe; an RS-FTW one never is.
        expected = on_audio or (backbone == STOCK and cpp == "with transcriber")
        got = caps.song_engine_status(js.COVER, js.ENGINE_YUE2, needs_audio=True, params=params)
        assert (got["status"] == "supported") is expected, (backbone, got)
        assert (caps.unsupported_reason(js.COVER, params) is None) is expected
        if expected:
            caps.check_params(js.COVER, params)
        else:
            with pytest.raises(js.ParamsError) as err:
                caps.check_params(js.COVER, params)
            assert err.value.field == "backbone"
            for text in (err.value.message, got["reason"]):
                assert "C:\\" not in text and str(tmp_path) not in text and tmp_path.name not in text
        # The runner agrees on where a supported cover runs: audio.cpp exactly when audio.cpp can run both steps.
        if backbone == STOCK:
            assert yue2_on_audiocpp(js.COVER, params, engine) is bool(on_audio)
        elif expected:
            assert yue2_on_audiocpp(js.COVER, params, engine) is True


@pytest.mark.parametrize("cpp,sheetsage2,stock,rs_ftw,backbone,words", [
    ("absent", False, True, False, STOCK, ["SheetSage2"]),          # the old transcriber files do not make it supported
    ("absent", True, False, True, STOCK, ["3B"]),                   # SheetSage2 and RS-FTW are not a 3B package
    ("absent", False, False, True, V2, ["SheetSage2"]),
    ("no transcriber", False, True, False, STOCK, ["SheetSage2", "transcriber"]),
    ("with transcriber", False, True, False, V2, ["SheetSage2"]),   # yue2.cpp cannot sing an RS-FTW backbone
], ids=["no yue2.cpp, no SheetSage2", "RS-FTW package is no 3B", "rs-ftw cover without SheetSage2",
        "yue2.cpp lacks the transcriber", "rs-ftw refused though yue2.cpp is here"])
def test_the_refusal_names_what_is_missing_and_no_folder_of_this_machine(
        tmp_path, monkeypatch, cpp, sheetsage2, stock, rs_ftw, backbone, words):
    _home, engine = _engine_at(tmp_path, monkeypatch, sheetsage2, stock, rs_ftw)
    reason = _caps_with(engine, cpp).unsupported_reason(js.COVER, {"engine": "yue2", "backbone": backbone})
    assert reason and all(w in reason for w in words), reason
    assert "C:\\" not in reason and "someone" not in reason and tmp_path.name not in reason


def test_a_cover_with_an_adapter_needs_yue2_cpp_whatever_audio_cpp_has(tmp_path, monkeypatch):
    _home, engine = _engine_at(tmp_path, monkeypatch)
    one = {"engine": "yue2", "backbone": STOCK, "adapters": [{"name": "voice"}]}
    assert _caps_with(engine, "absent").unsupported_reason(js.COVER, one) is None
    two = {"engine": "yue2", "backbone": STOCK, "adapters": [{"name": "a"}, {"name": "b"}]}
    assert _caps_with(engine, "absent").unsupported_reason(js.COVER, two)
    assert _caps_with(engine, "with transcriber").unsupported_reason(js.COVER, two) is None


def test_the_report_judges_the_cover_for_the_stock_backbone_the_form_sends(tmp_path, monkeypatch):
    _home, engine = _engine_at(tmp_path, monkeypatch, sheetsage2=True, stock=False, rs_ftw=True)
    st = _caps_with(engine, "absent").song_engine_status(js.COVER, js.ENGINE_YUE2, needs_audio=True)
    assert st["status"] == "unsupported" and "3B" in st["reason"]      # an RS-FTW package alone does not enable Create



def _caps_ffmpeg(engine, cpp, ffmpeg=True):
    caps = _caps_with(engine, cpp)
    caps._ffmpeg_probe = lambda: ffmpeg
    return caps


def _by_backbone(caps):
    return caps.song_features()["cover"]["cover_by_backbone"]


def test_the_report_gives_the_cover_verdict_for_every_yue2_backbone_in_the_shape_of_cover_engines(tmp_path, monkeypatch):
    _home, engine = _engine_at(tmp_path, monkeypatch, sheetsage2=True, stock=True, rs_ftw=True)
    report = _caps_with(engine, "with transcriber").song_features()["cover"]
    got = report["cover_by_backbone"]
    assert list(got) == list(js.YUE2_BACKBONES)
    assert all(set(v) >= {"status", "reason"} for v in got.values())
    assert got[STOCK] == report["cover_engines"]["yue2"]       # stock is the verdict the engine key already gives
    assert {k: v["status"] for k, v in got.items()} == {STOCK: "supported", "rs-tw": "supported",
                                                          V2: "supported", "rs-ftw-4.6b": "unsupported"}


@pytest.mark.parametrize("cpp,sheetsage2,stock,rs_ftw,ffmpeg", itertools.product(
    ("absent", "no transcriber", "with transcriber"), (True, False), (True, False), (True, False), (True, False)))
def test_each_backbone_verdict_is_what_the_door_says_for_that_backbone(tmp_path, monkeypatch, cpp, sheetsage2, stock,
                                                                    rs_ftw, ffmpeg):
    _home, engine = _engine_at(tmp_path, monkeypatch, sheetsage2, stock, rs_ftw)
    caps = _caps_ffmpeg(engine, cpp, ffmpeg)
    got = _by_backbone(caps)
    for backbone, verdict in got.items():
        alone = caps.song_engine_status(js.COVER, js.ENGINE_YUE2, needs_audio=True, params={"backbone": backbone})
        assert verdict == alone, backbone
        # Every cell: the job's own refusal says the same as the report, and with ffmpeg so does `check_params`.
        params = {"engine": "yue2", "backbone": backbone}
        door = caps.unsupported_reason(js.COVER, params)
        assert (verdict["status"] == "supported") is (door is None), (backbone, verdict, door)
        if ffmpeg:
            if verdict["status"] == "supported":
                caps.check_params(js.COVER, params)
            else:
                with pytest.raises(js.ParamsError):
                    caps.check_params(js.COVER, params)
        assert "C:\\" not in verdict["reason"] and tmp_path.name not in verdict["reason"]


def test_rs_tw_is_refused_when_yue2_cpp_lacks_the_transcriber_though_stock_runs_on_audio_cpp(tmp_path, monkeypatch):
    _home, engine = _engine_at(tmp_path, monkeypatch, sheetsage2=True, stock=True, rs_ftw=True)
    got = _by_backbone(_caps_with(engine, "no transcriber"))
    assert got[STOCK]["status"] == "supported" and got[V2]["status"] == "supported"
    assert got["rs-tw"]["status"] == "unsupported" and "transcriber" in got["rs-tw"]["reason"]
    assert "C:\\" not in got["rs-tw"]["reason"] and tmp_path.name not in got["rs-tw"]["reason"]


def test_rs_ftw_is_judged_by_the_whole_rule_not_by_its_package_and_sheetsage2_alone(tmp_path, monkeypatch):
    _home, engine = _engine_at(tmp_path, monkeypatch, sheetsage2=True, stock=True, rs_ftw=True)
    ready = _by_backbone(_caps_ffmpeg(engine, "with transcriber", ffmpeg=True))
    assert ready[V2]["status"] == "supported"
    no_ffmpeg = _by_backbone(_caps_ffmpeg(engine, "with transcriber", ffmpeg=False))
    assert no_ffmpeg[V2]["status"] == "unsupported" and "ffmpeg" in no_ffmpeg[V2]["reason"]
    assert no_ffmpeg["rs-tw"]["status"] == "unsupported" and "ffmpeg" in no_ffmpeg["rs-tw"]["reason"]


def test_the_stock_verdict_is_a_copy_not_the_cover_engines_own_dict(tmp_path, monkeypatch):
    _home, engine = _engine_at(tmp_path, monkeypatch)
    report = _caps_with(engine, "with transcriber").song_features()["cover"]
    stock, engines = report["cover_by_backbone"][STOCK], report["cover_engines"]["yue2"]
    assert stock == engines and stock is not engines
    stock["status"] = "changed"
    assert engines["status"] == "supported"
    assert report["cover_by_backbone"]["rs-tw"] is not stock         # the neighbour: each backbone has its own


BOTH = (STOCK, "rs-tw")


@pytest.mark.parametrize("files,sheetsage2,stock_pkg", itertools.product(
    ((), (STOCK,), ("rs-tw",), BOTH), (True, False), (True, False)))
def test_a_yue2_cpp_backbone_is_sung_by_yue2_cpp_only_when_its_own_file_is_there(
        tmp_path, monkeypatch, files, sheetsage2, stock_pkg):
    """A usual yue2.cpp install (stock and the transcriber, no rs-tw) does not sing an rs-tw cover; only rs-tw there
    does not sing a stock one, unless audio.cpp does (SheetSage2 and the 3B package)."""
    _home, engine = _engine_at(tmp_path, monkeypatch, sheetsage2, stock_pkg)
    caps = _caps_with(engine, "with transcriber", files)
    got = _by_backbone(caps)
    expected = {"rs-tw": "rs-tw" in files, STOCK: (sheetsage2 and stock_pkg) or STOCK in files}
    for backbone, ok in expected.items():
        verdict = got[backbone]
        params = {"engine": "yue2", "backbone": backbone}
        assert (verdict["status"] == "supported") is ok, (backbone, verdict)
        assert (caps.unsupported_reason(js.COVER, params) is None) is ok
        if ok:
            caps.check_params(js.COVER, params)
        else:
            with pytest.raises(js.ParamsError) as err:      # the form and the door agree
                caps.check_params(js.COVER, params)
            assert err.value.field == "backbone"
            assert f"the {backbone} backbone file is not in its models folder" in verdict["reason"]
            for text in (err.value.message, verdict["reason"]):
                assert "C:" not in text and "<user>" not in text and tmp_path.name not in text


def test_an_rs_tw_cover_is_refused_with_no_yue2_cpp_binary_though_its_file_and_audio_cpp_packages_are_here(
        tmp_path, monkeypatch):
    _home, engine = _engine_at(tmp_path, monkeypatch, sheetsage2=True, stock=True, rs_ftw=True)
    got = _by_backbone(_caps_with(engine, "absent", BOTH))
    assert got["rs-tw"]["status"] == "unsupported" and "yue2.cpp is not available" in got["rs-tw"]["reason"]
    assert got[STOCK]["status"] == "supported" and got[V2]["status"] == "supported"   # audio.cpp sings these
    # the neighbour: the same files with the binary here
    assert _by_backbone(_caps_with(engine, "with transcriber", BOTH))["rs-tw"]["status"] == "supported"


@pytest.mark.parametrize("reason,kept", [
    ("the yue2.cpp server binary is missing (no yue2-server.exe in C:\\Users\\<user>\\bin)", False),
    ("the yue2.cpp server binary is missing (no yue2-server in /home/<user>/bin/)", False),
    ("yue2.cpp is not built in this DPC", True),
], ids=["windows path", "posix path", "no path"])
def test_a_refusal_for_the_missing_yue2_cpp_carries_no_folder_of_this_machine(tmp_path, monkeypatch, reason, kept):
    _home, engine = _engine_at(tmp_path, monkeypatch, sheetsage2=False, stock=False)    # no audio.cpp package either
    caps = _caps_with(engine, "absent", BOTH, reason=reason)
    for got in (caps.song_engine_status(js.COVER, js.ENGINE_YUE2, needs_audio=True),
                *_by_backbone(caps).values()):
        assert got["status"] == "unsupported"
        assert ("not built in this DPC" in got["reason"]) is kept
        assert "C:" not in got["reason"] and "<user>" not in got["reason"] and "/home" not in got["reason"]
        assert "not_installed" in got["reason"] or kept


def test_a_missing_package_or_sheetsage2_names_itself_per_backbone(tmp_path, monkeypatch):
    _home, engine = _engine_at(tmp_path, monkeypatch, sheetsage2=True, stock=True, rs_ftw=False)
    got = _by_backbone(_caps_with(engine, "absent"))
    assert got[STOCK]["status"] == "supported" and got["rs-tw"]["status"] == "unsupported"
    assert got[V2]["status"] == "unsupported" and got["rs-ftw-4.6b"]["status"] == "unsupported"
    _home, engine = _engine_at(tmp_path / "b", monkeypatch, sheetsage2=False, stock=True, rs_ftw=True)
    got = _by_backbone(_caps_with(engine, "absent"))
    assert "SheetSage2" in got[V2]["reason"] and "SheetSage2" in got[STOCK]["reason"]


# -- the run -----------------------------------------------------------------------------------


async def _cover_run(tmp_path, monkeypatch, cot="melody", vocal_only=False, seconds=SOURCE_S, pinned=True,
                     progress=None):
    """One cover job on a stock backbone with both packages here; returns what a test reads afterwards."""
    from dpc_client_core.music.identity import MediaTools
    from dpc_client_core.music.library import MusicLibrary
    rec = tmp_path / "rec"
    fake_env(monkeypatch, rec, "yue2,sheetsage2")
    monkeypatch.setattr(mp_prov, "_DEVICE_CACHE", {"gpu": "Test GPU", "driver": "580.0", "source": "test"})
    without_tools(monkeypatch)
    home, engine = _engine_at(tmp_path, monkeypatch, pinned=pinned)
    svc = Service(home)
    store = MusicJobStore(home, capabilities=_caps(engine))
    store.open()
    library = MusicLibrary(home, tools=MediaTools(ffmpeg=None, ffprobe=None), save_delay_s=0.01)
    await library.open()
    runner = _runner(store, engine, svc, home)
    runner._decode_control = fake_decoder
    if progress is not None:
        real = runner._progress

        async def seen(job_id, value, *a, **k):
            progress.append(value)
            return await real(job_id, value, *a, **k)
        runner._progress = seen

    async def the_library():
        return library
    runner._library = the_library
    try:
        entry = await library.register_generated(str(write_base(home / "music" / "Night Drive.wav", seconds)),
                                                 job_id="job_" + "1" * 16, lineage={"variant": 1})
        source = {"kind": "local", "content_hash": entry["content_hash"], "duration_s": seconds,
                  "title": "Night Drive"}
        params = {"caption": "russian rock, male vocal", "engine": "yue2", "lyrics": LINES, "cot": cot,
                  "variants": 1, "seed": 5, **({"vocal_only": True} if vocal_only else {})}
        job = store.create_job(js.COVER, params, track_id=entry["id"], base_version_id=VERSION, source=source)
        assert job["state"] == js.QUEUED, job.get("state_reason")
        stubs = _flac_stubs()
        with stubs[0], stubs[1]:
            await runner.run_job(job["id"])
        done = store.get_job(job["id"])
        if not pinned:
            return SimpleNamespace(rec=rec, job=done, runs=_recorded(rec, "tasks-run"), starts=starts(rec))
        assert done["state"] == js.REVIEW, done.get("state_reason")
        take = store.list_takes(job["id"])[0]
        lineage = library.get_entry(take["library_track_id"])["source"]["lineage"]
        return SimpleNamespace(rec=rec, store=store, job=done, take=take, runs=_recorded(rec, "tasks-run"),
                               side=sidecar_of(take), job_id=job["id"], lineage=lineage)
    finally:
        await engine.shutdown()
        await library.stop()
        await svc.stop_music_library()


@pytest.mark.asyncio
async def test_a_stock_cover_takes_its_score_from_sheetsage2_then_sings_it_on_one_start(tmp_path, monkeypatch):
    got = await _cover_run(tmp_path, monkeypatch)
    # One start of the server registers both packages; the score run comes first, then the song.
    [start] = starts(got.rec)
    ids = {m["id"] for m in start["config"]["models"]}
    assert {ac.SHEETSAGE2_MODEL_ID, "yue2-stock"} <= ids
    sheet, song = got.runs
    assert sheet["model"] == ac.SHEETSAGE2_MODEL_ID and sheet["request"].get("options") is None
    assert sheet["_input_wav"] == {"rate": 48000, "channels": 1}
    assert song["model"] == "yue2-stock"
    # YuE2 sings that score: the text as the cover prepared it, the floor at the source, the cap above it.
    options = song["request"]["options"]
    assert options["abc"].startswith("\n".join(SCORE_FIRST_LINES)) and options["cot"] == "melody"
    assert (options["semantic_min_tokens"], options["semantic_max_tokens"]) == (150, 175)
    assert options["style"].startswith("russian rock, male vocal") and song["request"]["seed"] == 5
    assert song["request"]["lyrics"] and "night drive, city lights" in song["request"]["lyrics"]
    # The score is a payload, as yue2.cpp's `/transcribe` answer is, and says which engine made it.
    names = [p["name"] for p in got.job["payloads"]]
    assert names[:3] == ["song.request.json", "transcribe.result.json", "run.v1.request.json"]
    stored = json.loads(got.store.read_payload(got.job_id, "transcribe.result.json"))
    assert stored["engine"] == "audio.cpp" and stored["abc"].startswith("X:1")
    # The take names audio.cpp for the song; the stored score above names it for the score (no new take key).
    assert got.take["engine"] == "audio.cpp" and got.take["title"] == "Cover of Night Drive (v1)"
    assert got.side["relation"] == "cover of" and got.side["engine"] == "audio.cpp"
    assert "score_engine" not in got.side["song"]
    assert got.side["song"]["score_abc_sha256"] == mp_prov.text_sha256(stored["abc"])
    assert got.side["song"]["length"]["semantic_min_tokens"] == 150
    assert got.side["song"]["length"]["semantic_max_tokens"] == 175
    assert "transcribe.result.json" in got.side["payloads"]


@pytest.mark.asyncio
async def test_cot_full_is_sent_as_it_is_with_the_same_score_and_length(tmp_path, monkeypatch):
    got = await _cover_run(tmp_path, monkeypatch, cot="full")
    options = got.runs[1]["request"]["options"]
    assert options["cot"] == "full" and options["abc"].startswith("X:1")
    assert (options["semantic_min_tokens"], options["semantic_max_tokens"]) == (150, 175)


@pytest.mark.asyncio
async def test_vocal_only_sends_the_score_with_the_instrument_voice_silenced(tmp_path, monkeypatch):
    kept = await _cover_run(tmp_path / "all", monkeypatch)
    vocal = await _cover_run(tmp_path / "vocal", monkeypatch, vocal_only=True)
    whole = kept.runs[1]["request"]["options"]["abc"]
    sent = vocal.runs[1]["request"]["options"]["abc"]
    assert "c4d4e4f4" in whole and "e4d4c4B4" in whole        # the Ins voice as SheetSage2 wrote it
    assert "c4d4e4f4" not in sent and "e4d4c4B4" not in sent  # turned into rests
    assert '"C"C4D4E4F4' in sent and "% chorus" in sent       # the Vocal voice and the sections stay
    # What is stored is SheetSage2's own score; the take says a thinned one was sent.
    stored = json.loads(vocal.store.read_payload(vocal.job_id, "transcribe.result.json"))["abc"]
    assert stored == whole
    assert vocal.side["song"]["score_sent_sha256"] == mp_prov.text_sha256(sent) != vocal.side["song"]["score_abc_sha256"]


@pytest.mark.asyncio
async def test_the_library_lineage_names_audio_cpp_as_the_take_and_the_record_do(tmp_path, monkeypatch):
    got = await _cover_run(tmp_path, monkeypatch)
    assert got.lineage["engine"] == got.take["engine"] == got.side["engine"] == "audio.cpp"
    assert got.lineage["relation"] == "cover of"


def _dress(engine_id=None):
    params = {"engine": "yue2", "source_track_id": "trk_1", "source_title": "t", "caption": "x"}
    return similar.SongDress(js.COVER, params, {}, {}, engine_id=engine_id)


def test_a_yue2_cpp_song_keeps_yue2_cpp_in_its_lineage_and_an_audio_cpp_song_names_audio_cpp():
    assert _dress().lineage(1)["engine"] == "yue2.cpp"
    assert _dress("audio.cpp").lineage(1)["engine"] == "audio.cpp"
    acestep = _dress()
    acestep.params = {**acestep.params, "engine": "acestep"}
    assert acestep.lineage(1)["engine"] == "acestep.cpp"


@pytest.mark.parametrize("song,score,expected", [
    (4852, 4306, 4852), (4306, 4852, 4852), (4306, 4306, 4306),
    (None, 4306, None), (4852, None, None), (None, None, None),
], ids=["song larger", "score larger", "equal", "song unmeasured", "score unmeasured", "both unmeasured"])
def test_a_covers_lease_is_the_larger_figure_only_when_both_are_known(song, score, expected):
    assert similar.cover_lease_vram(song, score) == expected


def test_sheetsage2_carries_the_figure_measured_on_2026_12_19():
    chosen = ac.SHEETSAGE2_PRECISIONS[ac.SHEETSAGE2_PRECISION]
    assert chosen.vram_mib == 4306 and "attention_tile_rows 1024" in chosen.vram_note and "5:17" in chosen.vram_note
    assert similar.cover_lease_vram(ac.YUE2_PRECISIONS[STOCK]["q8_0"].vram_mib, chosen.vram_mib) == 4852
    assert similar.cover_lease_vram(ac.YUE2_PRECISIONS[V2]["bf16"].vram_mib, chosen.vram_mib) is None


class _Runner:
    async def _check(self, job_id):
        return None

    async def _engine_call(self, job_id, engine, call):
        return await call

    engine_job_timeout_s = 600.0


class _Engine:
    def __init__(self, payload):
        self.payload = payload

    async def run_task(self, *_a, **_k):
        return {"artifacts": [{"id": "semantic", "payload": "WzFd"}, {"id": "score", "payload": self.payload}]}


ABC = "X:1\nT:night\nM:4/4\nK:C\n|CDEF|\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [ABC, "  " + ABC, None], ids=["plain", "indented", "base64"])
async def test_the_score_is_read_as_plain_abc_or_as_audio_cpps_base64(payload):
    import base64
    payload = payload or base64.b64encode(ABC.encode()).decode()
    for sent in (payload, "data:text/vnd.abc;base64," + base64.b64encode(ABC.encode()).decode()):
        raw = await similar._score_on_audiocpp(_Runner(), "job_1", _Engine(sent), None, 6.0)
        doc = json.loads(raw)
        assert doc["engine"] == "audio.cpp" and doc["abc"].strip() == ABC.strip()


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", ["", "   ", None, "%%%not base64%%%"], ids=["empty", "blank", "none", "garbage"])
async def test_a_score_that_is_neither_abc_nor_base64_is_a_failure(payload):
    from dpc_client_core.music.runner import _JobFailure
    with pytest.raises(_JobFailure):
        await similar._score_on_audiocpp(_Runner(), "job_1", _Engine(payload), None, 6.0)


@pytest.mark.asyncio
async def test_a_bad_yue2_package_fails_the_cover_before_the_score_run(tmp_path, monkeypatch):
    got = await _cover_run(tmp_path, monkeypatch, pinned=False)
    assert got.job["state"] == js.FAILED, got.job.get("state_reason")
    assert got.runs == [] and got.starts == []          # no server start, no SheetSage2 run
    assert "YuE2" in got.job["state_reason"] and str(tmp_path) not in got.job["state_reason"]


@pytest.mark.asyncio
async def test_a_covers_progress_only_goes_forward(tmp_path, monkeypatch):
    seen = []
    await _cover_run(tmp_path, monkeypatch, progress=seen)
    assert seen and all(b >= a for a, b in zip(seen, seen[1:])), seen


@pytest.mark.parametrize("cpp", ["absent", "no transcriber", "with transcriber"])
@pytest.mark.parametrize("sheetsage2", [True, False])
def test_a_cover_on_rs_tw_is_yue2_cpps_alone(tmp_path, monkeypatch, cpp, sheetsage2):
    """rs-tw is a yue2.cpp backbone (`YUE2_CPP_BACKBONES`): its cover runs there when yue2.cpp can transcribe, whatever
    audio.cpp holds, and is never refused for a package audio.cpp lacks (Anti, team chat 819)."""
    _home, engine = _engine_at(tmp_path, monkeypatch, sheetsage2, True, True)
    caps = _caps_with(engine, cpp)
    params = {"engine": "yue2", "backbone": "rs-tw"}
    reason = caps.unsupported_reason(js.COVER, params)
    if cpp == "with transcriber":
        assert reason is None
        caps.check_params(js.COVER, params)
    else:
        assert reason and "yue2.cpp" in reason and "audio.cpp" not in reason, reason
    assert yue2_on_audiocpp(js.COVER, params, engine) is False
