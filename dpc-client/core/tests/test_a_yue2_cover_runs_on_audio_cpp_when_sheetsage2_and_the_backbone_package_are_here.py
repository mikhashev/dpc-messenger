"""A YuE2 cover runs on audio.cpp when audio.cpp can run both its steps (Mike's call, team chat 783 and 791,
2026-12-19): the score comes from SheetSage2 on audio.cpp (`POST /v1/tasks/run`, the levelled mono source at 48 kHz),
then YuE2 on audio.cpp sings from that score (`options.abc`, `semantic_min_tokens` at the source's own frame count,
`semantic_max_tokens` at the cap yue2.cpp's request gives), both on one start of the server under the job's one lease.
When audio.cpp cannot (no SheetSage2 package, no YuE2 package for the backbone, an adapter) the cover stays on yue2.cpp.
A cover is let through for an RS-FTW backbone too; same style on RS-FTW is still refused at the door.
"""

import json
import math
from types import SimpleNamespace

import pytest

from dpc_client_core.music import audiocpp as ac
from dpc_client_core.music import job_schemas as js
from dpc_client_core.music import provenance as mp_prov
from dpc_client_core.music import similar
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
     _ready(), False),
    (js.COVER, {"engine": "yue2", "backbone": STOCK}, SimpleNamespace(yue2_problem=lambda b: None), False),  # no report
    (js.COVER, {"engine": "yue2", "backbone": STOCK}, None, False),                           # no audio.cpp here
    (js.COVER, {"engine": "yue2", "backbone": V2}, _ready(), True),                           # only audio.cpp has it
    (js.COVER, {"engine": "acestep"}, _ready(), False),
    (js.GENERATE_SIMILAR, {"engine": "yue2", "backbone": STOCK}, _ready(), False),
    (js.GENERATE_FROM_LYRICS, {"engine": "yue2", "backbone": STOCK}, _ready(sheetsage2_problem="no package"), True),
], ids=["stock cover", "default backbone", "no SheetSage2 package", "no 3B package", "an adapter", "no report",
        "no audio.cpp", "rs-ftw cover", "acestep", "same style", "from lyrics needs no SheetSage2"])
def test_a_cover_goes_to_audio_cpp_only_when_both_its_packages_are_here(job_type, params, engine, expected):
    assert yue2_on_audiocpp(job_type, params, engine) is expected


def _cover_params(**extra):
    return {"caption": "x", "engine": "yue2", "lyrics": ["la"], "source_title": "t", "source_kind": "local",
            "source_content_hash": "sha256:" + "a" * 64, "source_duration_s": 30.0, **extra}


@pytest.mark.parametrize("backbone", [V2, "rs-ftw-4.6b", STOCK])
def test_a_cover_is_let_through_the_door_for_every_backbone_and_same_style_only_for_the_one_yue2_cpp_runs(backbone):
    out = js.normalize_params_song(js.COVER, _cover_params(backbone=backbone), track_id="trk_1")
    assert out["backbone"] == backbone and out["cot"] == "melody"
    if backbone in js.YUE2_AUDIOCPP_BACKBONES:
        with pytest.raises(js.ParamsError) as err:
            same = {k: v for k, v in _cover_params(backbone=backbone).items() if k != "lyrics"}
            js.normalize_params_song(js.GENERATE_SIMILAR, {**same, "lyrics_mode": "none"}, track_id="trk_1")
        assert err.value.field == "backbone" and "runs on audio.cpp" in err.value.message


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


def _engine_at(tmp_path, monkeypatch, sheetsage2=True, stock=True, rs_ftw=False):
    home = tmp_path / "dpc"
    install_binary(home)
    engine = make_engine(home)
    models_dir = ac.default_models_dir(home)
    if stock:
        _stock_package(models_dir, monkeypatch)
    if rs_ftw:
        _package(models_dir, monkeypatch, V2)
    if sheetsage2:
        path = models_dir / ac.SHEETSAGE2_PACKAGE
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"GGUF sheetsage2 stand-in")
        pin_stand_in(monkeypatch, path, "sheetsage2", ac.SHEETSAGE2_PRECISION)
    return home, engine


@pytest.mark.parametrize("sheetsage2,stock,rs_ftw,status", [
    (True, True, False, "supported"),
    (True, False, True, "supported"),           # an RS-FTW package alone is a YuE2 package for the cover too
    (False, True, False, "unsupported"),        # yue2.cpp reports no transcriber here either: nothing runs it
    (True, False, False, "unsupported"),
], ids=["both packages", "sheetsage2 and rs-ftw", "no SheetSage2 package", "no YuE2 package"])
def test_the_cover_is_offered_when_audio_cpp_can_run_it_and_yue2_cpp_cannot_transcribe(
        tmp_path, monkeypatch, sheetsage2, stock, rs_ftw, status):
    _home, engine = _engine_at(tmp_path, monkeypatch, sheetsage2, stock, rs_ftw)
    caps = _caps(engine)
    got = caps.song_engine_status(js.COVER, js.ENGINE_YUE2, needs_audio=True)
    assert got["status"] == status, got
    if status == "unsupported":
        assert "yue2.cpp cover" in got["reason"]


# -- the run -----------------------------------------------------------------------------------


async def _cover_run(tmp_path, monkeypatch, cot="melody", vocal_only=False, seconds=SOURCE_S):
    """One cover job on a stock backbone with both packages here; returns what a test reads afterwards."""
    from dpc_client_core.music.identity import MediaTools
    from dpc_client_core.music.library import MusicLibrary
    rec = tmp_path / "rec"
    fake_env(monkeypatch, rec, "yue2,sheetsage2")
    monkeypatch.setattr(mp_prov, "_DEVICE_CACHE", {"gpu": "Test GPU", "driver": "580.0", "source": "test"})
    without_tools(monkeypatch)
    home, engine = _engine_at(tmp_path, monkeypatch)
    svc = Service(home)
    store = MusicJobStore(home, capabilities=_caps(engine))
    store.open()
    library = MusicLibrary(home, tools=MediaTools(ffmpeg=None, ffprobe=None), save_delay_s=0.01)
    await library.open()
    runner = _runner(store, engine, svc, home)
    runner._decode_control = fake_decoder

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
        assert done["state"] == js.REVIEW, done.get("state_reason")
        take = store.list_takes(job["id"])[0]
        return SimpleNamespace(rec=rec, store=store, job=done, take=take, runs=_recorded(rec, "tasks-run"),
                               side=sidecar_of(take), job_id=job["id"])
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
