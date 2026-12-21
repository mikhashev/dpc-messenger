"""YUE2-RUNS-ON-YUE2-CPP-WHERE-AUDIO-CPP-COULD-RUN-ALL-BUT-SAME-STYLE, second slice (Mike's call, 2026-12-18, team chat
728): the YuE2 3B package (`stock`) runs on audio.cpp when it is here, and yue2.cpp keeps everything else.

The package is a folder: the main GGUF at the chosen precision, the F16 VAE and four sidecars. The server registers
the folder, and the session loads `yue2.model_gguf` and `yue2.vae_gguf` from it. A `stock` job goes to audio.cpp
when it is from text or from lyrics, names no adapter and the whole package is here. The choice is made once at the
start of its run. Anything else stays on yue2.cpp. The pins cover every file of the package, and the record names
the main GGUF and the VAE with the 3B licence (CC BY-NC 4.0).
"""

import dataclasses
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from dpc_client_core.managers import music_model_fetcher as mmf
from dpc_client_core.music import audiocpp as ac
from dpc_client_core.music import job_schemas as js
from dpc_client_core.music.runner import yue2_on_audiocpp
from dpc_client_core.music import provenance as mp_prov
from dpc_client_core.music.jobs import MusicJobStore
from tests._music_job_commands_helpers import Service, without_tools
from tests.test_a_text_job_on_ace_music_runs_on_audio_cpp_one_request_per_variant import (
    _flac_stubs, _recorded, _runner,
)
from tests.test_a_yue2_job_with_an_rs_ftw_backbone_runs_on_audio_cpp import _caps
from tests.test_the_audio_cpp_server_is_started_by_dpc_and_unloads_its_model_when_it_lets_go_of_the_card import (
    fake_env, install_binary, make_engine, pin_stand_in, starts,
)

STOCK = ac.YUE2_STOCK
MAIN_BYTES = b"GGUF yue2 3b stand-in"


def _stock_package(models_dir: Path, monkeypatch=None, precision: str = "q8_0", skip: str = "") -> Path:
    """The 3B package at `precision`: its main GGUF and every companion but the one named `skip`. With
    `monkeypatch`, each file is pinned as it is, so a job's sha256 check passes."""
    chosen = ac.YUE2_PRECISIONS[STOCK][precision]
    main = models_dir / chosen.package
    main.parent.mkdir(parents=True, exist_ok=True)
    main.write_bytes(MAIN_BYTES + precision.encode())
    models = mmf.for_package("yue2", STOCK)
    for rel in chosen.companions:
        if rel.name == skip:
            continue
        path = models_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"companion " + rel.name.encode())
        if monkeypatch is not None:
            data = path.read_bytes()
            monkeypatch.setitem(models.COMPANIONS, rel.as_posix(), dataclasses.replace(
                models.COMPANIONS[rel.as_posix()], sha256=hashlib.sha256(data).hexdigest(), size=len(data)))
    if monkeypatch is not None:
        pin_stand_in(monkeypatch, main, "yue2", precision, STOCK)
    return main


def _engine(tmp_path, settings=None):
    home = tmp_path / "dpc"
    install_binary(home)
    return home, make_engine(home, settings)


# -- the package -------------------------------------------------------------------------------


@pytest.mark.parametrize("precision,main", [("q8_0", "yue2-3b-q8_0.gguf"), ("bf16", "yue2-3b-bf16.gguf")])
def test_the_package_is_registered_by_its_folder_and_names_its_files_by_session_options(tmp_path, precision, main):
    home, engine = _engine(tmp_path, {"audiocpp_yue2_precision": precision})
    models_dir = ac.default_models_dir(home)
    _stock_package(models_dir, precision=precision)
    reg = engine.yue2_registration(STOCK)
    assert reg.as_config() == {
        "id": "yue2-stock", "family": "yue2", "path": str(models_dir / "Yue2-3B-GGUF"), "task": "gen",
        "mode": "offline", "lazy": True,
        "session_options": {"yue2.model_gguf": main, "yue2.vae_gguf": "yue2-vae-f16.gguf"}}
    # A package of one file still registers that file, with no session options.
    assert "session_options" not in engine.yue2_registration("rs-ftw-4.6b-v2", ac.YUE2_PRECISIONS["rs-ftw-4.6b-v2"]["q8_0"]).as_config()


@pytest.mark.parametrize("missing", ["", "yue2-3b-q8_0.gguf", "yue2-vae-f16.gguf", "yue2-qwen.tiktoken",
                                     "yue2-vae-config.json"])
def test_the_package_is_here_only_when_every_file_is(tmp_path, monkeypatch, missing):
    home, engine = _engine(tmp_path)
    models_dir = ac.default_models_dir(home)
    main = _stock_package(models_dir, monkeypatch, skip=missing)   # pinned as written: the download's size test passes
    if missing == main.name:
        main.unlink()
    problem = engine.yue2_problem(STOCK)
    if missing:
        assert problem and "YuE2 3B" in problem and str(tmp_path) not in problem
        assert not engine.package_install_info("yue2", STOCK)["model_files_present"]
    else:
        assert problem is None and engine.package_install_info("yue2", STOCK)["model_files_present"]


def test_a_companion_that_differs_from_its_pin_is_named(tmp_path, monkeypatch):
    home, engine = _engine(tmp_path)
    models_dir = ac.default_models_dir(home)
    _stock_package(models_dir, monkeypatch)
    chosen = ac.YUE2_PRECISIONS[STOCK]["q8_0"]
    assert engine.package_pin_problem("yue2", chosen, STOCK) is None
    (models_dir / ac.YUE2_STOCK_VAE).write_bytes(b"other VAE weights")
    problem = engine.package_pin_problem("yue2", chosen, STOCK)
    assert problem.startswith("the YuE2 3B package (Q8_0) differs from the one DPC pins (yue2-vae-f16.gguf")
    assert str(tmp_path) not in problem


def test_the_download_brings_the_main_gguf_with_its_companions_at_the_pinned_revision():
    models = mmf.for_package("yue2", STOCK)
    assert (models.DOWNLOAD_NAME, models.ENGINE) == ("audiocpp-yue2-stock-models", "yue2-stock")
    targets = [f.target for f in models.files({"precision": "bf16"})]
    assert targets[0] == "Yue2-3B-GGUF/yue2-3b-bf16.gguf"
    assert targets[1:] == [p.as_posix() for p in ac.YUE2_STOCK_COMPANIONS]
    assert {f.revision for f in models.files({"precision": "q8_0"})} == {mmf.YUE2_GGUF_REVISION}
    assert models.LICENCE["key"] == "cc-by-nc-4.0" and ac.package_licence("yue2", STOCK) == "cc-by-nc-4.0"
    # The dialog's size is the whole download, companions included (the payload's size_bytes, not the purpose).
    assert sum(f["size_bytes"] for f in models.missing_files({"precision": "q8_0", "models_dir": "nowhere"})) == \
        4264195616 + models.companions_size()


# -- where a stock job runs --------------------------------------------------------------------


def _ready_engine(problem=None):
    return SimpleNamespace(yue2_problem=lambda backbone: problem if backbone == STOCK else "not this one")


@pytest.mark.parametrize("job_type,params,engine,expected", [
    (js.GENERATE_FROM_TEXT, {"engine": "yue2", "backbone": STOCK, "adapters": []}, _ready_engine(), True),
    (js.GENERATE_FROM_TEXT, {"engine": "yue2"}, _ready_engine(), True),                       # the default backbone
    (js.GENERATE_FROM_LYRICS, {"engine": "yue2", "backbone": STOCK}, _ready_engine(), True),
    (js.GENERATE_FROM_TEXT, {"engine": "yue2", "backbone": STOCK,
                             "adapters": [{"name": "voice", "music": 0.4, "sound": 0.3}]}, _ready_engine(), True),
    (js.GENERATE_FROM_TEXT, {"engine": "yue2", "backbone": STOCK,
                             "adapters": [{"name": "a"}, {"name": "b"}]}, _ready_engine(), False),
    (js.GENERATE_FROM_TEXT, {"engine": "yue2", "backbone": STOCK}, _ready_engine("no package"), False),
    (js.GENERATE_FROM_TEXT, {"engine": "yue2", "backbone": STOCK}, None, False),               # no audio.cpp here
    (js.COVER, {"engine": "yue2", "backbone": STOCK}, _ready_engine(), False),
    (js.GENERATE_SIMILAR, {"engine": "yue2", "backbone": STOCK}, _ready_engine(), False),
    (js.GENERATE_FROM_TEXT, {"engine": "yue2", "backbone": "rs-tw"}, _ready_engine(), False),
    (js.GENERATE_FROM_TEXT, {"engine": "yue2", "backbone": "rs-ftw-4.6b-v2"}, None, True),     # only audio.cpp has it
    (js.GENERATE_FROM_TEXT, {"engine": "acestep"}, _ready_engine(), False),
], ids=["stock from text", "default backbone", "stock from lyrics", "one adapter", "two adapters", "package missing",
        "no audio.cpp", "cover", "same style", "rs-tw", "rs-ftw", "another engine"])
def test_a_stock_job_goes_to_audio_cpp_only_when_it_can_run_there(job_type, params, engine, expected):
    assert yue2_on_audiocpp(job_type, params, engine) is expected


def _rig(tmp_path, monkeypatch, yue2_state="stopped"):
    rec = tmp_path / "rec"
    fake_env(monkeypatch, rec, "yue2")
    monkeypatch.setattr(mp_prov, "_DEVICE_CACHE", {"gpu": "Test GPU", "driver": "580.0", "source": "test"})
    without_tools(monkeypatch)
    home, engine = _engine(tmp_path)
    main = _stock_package(ac.default_models_dir(home), monkeypatch)
    svc = Service(home)
    store = MusicJobStore(home, capabilities=_caps(engine, yue2_state))
    store.open()
    return rec, home, engine, main, svc, store


@pytest.mark.asyncio
async def test_a_stock_job_runs_on_audio_cpp_and_its_record_names_the_3b_files(tmp_path, monkeypatch):
    rec, home, engine, main, svc, store = _rig(tmp_path, monkeypatch)
    params = {"lyrics": "[verse]\nline one\n\n[chorus]\nline two", "style": "folk ballad, male vocal", "variants": 1,
              "duration_s": 30, "seed": 3, "engine": js.ENGINE_YUE2, "backbone": STOCK}
    job = store.create_job(js.GENERATE_FROM_TEXT, params)
    assert job["state"] == js.QUEUED, job
    runner = _runner(store, engine, svc, home, [])
    try:
        stubs = _flac_stubs()
        with stubs[0], stubs[1]:
            await runner.run_job(job["id"])
        done = store.get_job(job["id"])
        assert done["state"] == js.REVIEW, done.get("state_reason")
        [start] = starts(rec)
        [reg] = [m for m in start["config"]["models"] if m["id"] == "yue2-stock"]
        assert Path(reg["path"]) == main.parent and reg["session_options"]["yue2.model_gguf"] == main.name
        assert [r["model"] for r in _recorded(rec, "tasks-run")] == ["yue2-stock"]
        [take] = store.list_takes(job["id"])
        assert take["engine"] == "audio.cpp"
        out_dir = runner.generated_root / job["id"]
        [record] = [json.loads(p.read_text(encoding="utf-8")) for p in out_dir.glob("*_v1.json")]
        assert record["engine"] == "audio.cpp" and record["backbone"] == STOCK
        files = {m["file"]: m for m in record["models"]}
        assert set(files) == {main.name, "yue2-vae-f16.gguf"}
        assert {m["licence"] for m in files.values()} == {"cc-by-nc-4.0"}
        assert record["licence"]["non_commercial"] is True
        assert "unknown" not in {p["licence"] for p in record["licence"]["components"] if p["role"] == "weights"}
        assert str(tmp_path) not in json.dumps(record)
        assert runner._yue2_on_audiocpp == {}   # the choice is forgotten when the run ends
    finally:
        await engine.shutdown()
        await svc.stop_music_library()


# -- what the Create form and the checks see -----------------------------------------------------


def test_the_form_shows_audio_cpp_beside_stock_and_a_stock_job_passes_without_yue2_cpp(tmp_path, monkeypatch):
    rec, home, engine, main, svc, store = _rig(tmp_path, monkeypatch, yue2_state="not_installed")
    caps = _caps(engine, "not_installed")
    form = caps._form_info(js.ENGINE_YUE2)
    assert form["backbones"][STOCK]["audiocpp"]["present"] is True
    # yue2.cpp is not here: YuE2 is offered through audio.cpp, the 3B package counting as ready.
    status = caps.engine_status(js.ENGINE_YUE2)
    assert status.available and status.engine_id == "audio.cpp" and "stock" in status.reason
    caps.check_params(js.GENERATE_FROM_TEXT, {"engine": "yue2", "backbone": STOCK, "adapters": []})
    # With no instrumental adapter present on audio.cpp, choose_engine falls back to ACE-Step when available.
    out, choice = caps.choose_engine(js.GENERATE_FROM_TEXT, {"engine": "yue2", "backbone": STOCK, "lyrics": None,
                                                             "style": "ambient piano"}, at="test")
    assert choice and choice["rule"] == "instrumental" and choice["engine"] == js.ENGINE_ACESTEP


def test_the_3b_package_states_the_peak_measured_at_q8_0_and_none_at_bf16():
    # Measured alone on an empty card, one 60 s song, 2026-12-19 (the A/B Mike listened to, team chat 787).
    q8, bf16 = ac.YUE2_PRECISIONS[STOCK]["q8_0"], ac.YUE2_PRECISIONS[STOCK]["bf16"]
    assert (q8.vram_mib, "2026-12-19" in q8.vram_note) == (4852, True)
    assert (bf16.vram_mib, bf16.vram_note) == (None, "unmeasured")
