"""The report says where YuE2 runs, in ACE-Step's shape and words (`engines.acestep.runs_on_by_job`), so the UI's YuE2
label and detail line tell the truth instead of always saying yue2.cpp:

- `engines.yue2.runs_on_by_job[job_type]` is `{engine, reason}` for that job type with the stock backbone and no adapter;
- `engines.yue2.runs_on_by_backbone[backbone]` for a song from text on that backbone, no adapter;
- `engines.yue2.runs_on_with_adapter` for a song from text on the stock backbone with an adapter.

`engine` is the runner's own answer (`runner.yue2_on_audiocpp`), asked once per case; here the expectation is worked out
by hand from which packages are on disk, so a drift between the two shows. The reason carries no path (the report reaches
peers).
"""

import itertools

import pytest

from dpc_client_core.music import audiocpp as ac
from dpc_client_core.music import job_schemas as js
from dpc_client_core.music.capabilities import EngineStatus, MusicCapabilities
from dpc_client_core.music.runner import yue2_on_audiocpp
from tests.test_a_same_style_song_runs_on_audio_cpp_when_the_audio_tokenizer_and_the_backbone_package_are_here import (
    _tokenizer_package,
)
from tests.test_a_stock_yue2_job_runs_on_audio_cpp_when_its_3b_package_is_here import _stock_package
from tests.test_a_yue2_cover_runs_on_audio_cpp_when_sheetsage2_and_the_backbone_package_are_here import (
    pin_stand_in,
)
from tests.test_a_yue2_job_with_an_rs_ftw_backbone_runs_on_audio_cpp import V2
from tests.test_the_audio_cpp_server_is_started_by_dpc_and_unloads_its_model_when_it_lets_go_of_the_card import (
    install_binary, make_engine,
)

AUDIO, CPP = js.RUNS_ON_AUDIOCPP, js.RUNS_ON_YUE2_CPP


def _engine_at(tmp_path, monkeypatch, *, stock, sheetsage2, tokenizer, binary=True):
    home = tmp_path / "dpc"
    if binary:
        install_binary(home)
    engine = make_engine(home)
    models_dir = ac.default_models_dir(home)
    if stock:
        _stock_package(models_dir, monkeypatch)
    if sheetsage2:
        path = models_dir / ac.SHEETSAGE2_PACKAGE
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"GGUF sheetsage2 stand-in")
        pin_stand_in(monkeypatch, path, "sheetsage2", ac.SHEETSAGE2_PRECISION)
    if tokenizer:
        _tokenizer_package(models_dir, monkeypatch)
    return engine


def _caps(engine=None):
    stopped = lambda: EngineStatus(state="stopped", reason="ok", supervised=True)  # noqa: E731
    engines = {js.ENGINE_YUE2: stopped, js.ENGINE_ACESTEP: stopped}
    if engine is not None:
        engines[ac.KEY] = engine
    return MusicCapabilities(engines=engines, ffmpeg_probe=lambda: True)


TABLE = list(itertools.product((True, False), repeat=3))


@pytest.mark.parametrize("stock,sheetsage2,tokenizer", TABLE,
                         ids=[f"3b {int(a)}, sheetsage2 {int(b)}, tokenizer {int(c)}" for a, b, c in TABLE])
def test_each_job_type_names_audio_cpp_exactly_when_its_packages_are_here(tmp_path, monkeypatch, stock, sheetsage2,
                                                                          tokenizer):
    engine = _engine_at(tmp_path, monkeypatch, stock=stock, sheetsage2=sheetsage2, tokenizer=tokenizer)
    entry = _caps(engine).report()["engines"]["yue2"]
    by_job = entry["runs_on_by_job"]
    assert list(by_job) == [js.GENERATE_FROM_TEXT, js.GENERATE_FROM_LYRICS, js.COVER, js.GENERATE_SIMILAR]
    expected = {js.GENERATE_FROM_TEXT: stock, js.GENERATE_FROM_LYRICS: stock, js.COVER: stock and sheetsage2,
                js.GENERATE_SIMILAR: stock and tokenizer}
    for job_type, on_audiocpp in expected.items():
        answer = by_job[job_type]
        assert answer["engine"] == (AUDIO if on_audiocpp else CPP), (job_type, answer)
        assert answer["engine"] in js.RUNS_ON_ENGINES and answer["reason"].strip()
        # the runner's own answer for the same case, asked directly
        assert yue2_on_audiocpp(job_type, {"engine": "yue2", "backbone": "stock"}, engine) is on_audiocpp
        assert "C:\\" not in answer["reason"] and tmp_path.name not in answer["reason"] and "<user>" not in answer["reason"]


@pytest.mark.parametrize("stock", [True, False])
def test_the_answer_depends_on_the_backbone_and_an_adapter_and_the_report_gives_each(tmp_path, monkeypatch, stock):
    engine = _engine_at(tmp_path, monkeypatch, stock=stock, sheetsage2=False, tokenizer=False)
    entry = _caps(engine).report()["engines"]["yue2"]
    by_backbone = entry["runs_on_by_backbone"]
    assert list(by_backbone) == list(js.YUE2_BACKBONES)
    assert {b: v["engine"] for b, v in by_backbone.items()} == {
        "stock": AUDIO if stock else CPP, "rs-tw": CPP, "rs-ftw-4.6b-v2": AUDIO, "rs-ftw-4.6b": AUDIO}
    # one adapter runs on audio.cpp when the 3B package is here; two conflicting adapters stay on yue2.cpp
    assert entry["runs_on_with_adapter"]["engine"] == (AUDIO if stock else CPP)
    assert ("adapter" if stock else "YuE2 3B") in entry["runs_on_with_adapter"]["reason"]
    assert yue2_on_audiocpp(js.GENERATE_FROM_TEXT, {"engine": "yue2", "backbone": "stock", "adapters": [{"name": "a"}]},
                            engine) is stock
    assert yue2_on_audiocpp(js.GENERATE_FROM_TEXT, {"engine": "yue2", "backbone": "stock",
                                                    "adapters": [{"name": "a"}, {"name": "b"}]}, engine) is False
    assert "rs-tw" in by_backbone["rs-tw"]["reason"] and "audio.cpp has no package" in by_backbone["rs-tw"]["reason"]


def test_without_the_audio_cpp_server_every_case_is_yue2_cpp_and_the_reason_says_why(tmp_path, monkeypatch):
    engine = _engine_at(tmp_path, monkeypatch, stock=True, sheetsage2=True, tokenizer=True, binary=False)
    entry = _caps(engine).report()["engines"]["yue2"]
    assert {v["engine"] for k, v in entry["runs_on_by_job"].items()} == {CPP}
    assert "audio.cpp is not installed" in entry["runs_on_by_job"][js.GENERATE_FROM_TEXT]["reason"]
    # the report may still name an RS-FTW backbone's engine: the rule sends it to audio.cpp, the only engine that sings it
    assert entry["runs_on_by_backbone"]["rs-ftw-4.6b-v2"]["engine"] == AUDIO
    # audio.cpp not among the engines at all
    bare = _caps().report()["engines"]["yue2"]
    assert {v["engine"] for v in bare["runs_on_by_job"].values()} == {CPP}
    assert "audio.cpp is not set up" in bare["runs_on_by_job"][js.COVER]["reason"]


def test_the_field_is_beside_acestep_s_and_a_single_test_probe_reports_neither():
    with_engines = _caps().report()["engines"]
    assert "runs_on_by_job" in with_engines["acestep"] and "runs_on_by_job" in with_engines["yue2"]
    assert "runs_on_by_job" not in with_engines["acemusic"]
    single = MusicCapabilities(lambda: EngineStatus(state="stopped", reason="the probe", supervised=True)).report()
    assert all("runs_on_by_job" not in v for v in single["engines"].values())


def test_a_probe_that_raises_does_not_break_the_report(tmp_path, monkeypatch):
    engine = _engine_at(tmp_path, monkeypatch, stock=True, sheetsage2=True, tokenizer=True)

    def broken(backbone):
        raise RuntimeError("boom")

    engine.yue2_problem = broken
    entry = _caps(engine).report()["engines"]["yue2"]
    assert entry["runs_on_by_job"][js.GENERATE_FROM_TEXT]["engine"] == CPP
    assert entry["runs_on_by_backbone"][V2]["engine"] == AUDIO      # an RS-FTW backbone has no other engine
