"""A same-style song runs on audio.cpp when audio.cpp can run both its steps (YUE2-RUNS-ON-YUE2-CPP-WHERE-AUDIO-CPP-COULD-
RUN-ALL-BUT-SAME-STYLE and AUDIO-CPP-YUE2-CANNOT-TURN-AUDIO-INTO-SEMANTIC-TOKENS-SO-SAME-STYLE-CANNOT-MOVE, 2026-12-20):
the section of the source is cut into its own WAV (audio.cpp normalises over the whole file it is given), the YuE2 audio
tokenizer in the session turns it into codes (`stop_after` `prefix`, `semantic_prefix_audio`), and each variant's
`POST /v1/tasks/run` opens on those codes (`options.semantic_prefix`, the cot off, `guidance_scale` 2.0, the floor and
the cap counting the section's frames), all on one start of the server under the job's one lease. The audio tokenizer is
its own package (the head and the MERT file it reads), pinned and downloaded like the others. When audio.cpp cannot (no
tokenizer package, no package for the backbone, the server missing) a stock same-style song stays on yue2.cpp, if yue2.cpp
can tokenize; an RS-FTW backbone has no other engine. One rule decides at the door, in the report and in the runner
(`MusicCapabilities._same_style_problem`, `runner.yue2_on_audiocpp`). The server is `_fake_audiocpp_server.py` (mode `yue2`).
"""

import dataclasses
import hashlib
import itertools
import json
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse
from urllib.request import url2pathname

import pytest

from dpc_client_core.managers import music_model_fetcher as mmf
from dpc_client_core.music import audiocpp as ac
from dpc_client_core.music import job_schemas as js
from dpc_client_core.music import provenance as mp_prov
from dpc_client_core.music import qc as qc_
from dpc_client_core.music import region_edit as re_
from dpc_client_core.music import similar
from dpc_client_core.music.capabilities import EngineStatus, MusicCapabilities
from dpc_client_core.music.jobs import MusicJobStore
from dpc_client_core.music.runner import build_yue2_audiocpp_body, variant_seed, yue2_on_audiocpp
from tests._music_job_commands_helpers import Service, without_tools
from tests.test_a_same_style_take_on_yue2_sings_the_sections_words_first_is_cut_at_the_lyrics_first_line_and_ranked_by_the_words_heard import (  # noqa: E501
    LYRICS, _Whisper, _words,
)
from tests.test_a_song_from_a_library_track_is_a_cover_a_same_style_song_or_a_song_from_its_lyrics import (
    fake_decoder, sidecar_of, write_base,
)
from tests.test_a_stock_yue2_job_runs_on_audio_cpp_when_its_3b_package_is_here import _stock_package
from tests.test_a_text_job_on_ace_music_runs_on_audio_cpp_one_request_per_variant import (
    _flac_stubs, _recorded, _runner, _wav_in,
)
from tests.test_a_yue2_job_with_an_rs_ftw_backbone_runs_on_audio_cpp import V2, _package
from tests.test_the_audio_cpp_server_is_started_by_dpc_and_unloads_its_model_when_it_lets_go_of_the_card import (
    fake_env, install_binary, make_engine, starts,
)

STOCK = ac.YUE2_STOCK
VERSION = "ver_0123456789abcdef"
HEAD = ac.YUE2_AUDIO_TOKENIZER_PRECISIONS[ac.YUE2_AUDIO_TOKENIZER_PRECISION]
FAMILY = ac.YUE2_AUDIO_TOKENIZER_FAMILY
SOURCE_S = 14.0


# -- the package ---------------------------------------------------------------------------------


def _tokenizer_package(models_dir: Path, monkeypatch=None, mert: bool = True) -> Path:
    """The tokenizer head and (unless `mert` is False) its MERT file; with `monkeypatch`, both pinned as they are, so a
    job's sha256 check passes."""
    head = models_dir / HEAD.package
    head.parent.mkdir(parents=True, exist_ok=True)
    head.write_bytes(b"GGUF yue2 audio tokenizer stand-in")
    models = mmf.for_package(FAMILY)
    if mert:
        path = models_dir / ac.YUE2_MERT
        path.write_bytes(b"GGUF MERT stand-in")
        if monkeypatch is not None:
            data = path.read_bytes()
            monkeypatch.setitem(models.COMPANIONS, ac.YUE2_MERT.as_posix(), dataclasses.replace(
                models.COMPANIONS[ac.YUE2_MERT.as_posix()], sha256=hashlib.sha256(data).hexdigest(), size=len(data)))
    if monkeypatch is not None:
        data = head.read_bytes()
        monkeypatch.setitem(models.PRECISIONS, ac.YUE2_AUDIO_TOKENIZER_PRECISION, dataclasses.replace(
            models.PRECISIONS[ac.YUE2_AUDIO_TOKENIZER_PRECISION], sha256=hashlib.sha256(data).hexdigest(),
            size=len(data)))
    return head


def test_the_audio_tokenizer_is_pinned_from_the_repository_yue2_cpp_already_pins_with_both_its_files():
    models = mmf.for_package(FAMILY)
    assert models is mmf.AUDIOCPP_YUE2_AUDIO_TOKENIZER_MODELS and models.DOWNLOAD_NAME == "audiocpp-yue2-audio-tokenizer-models"
    assert models is mmf.SETS["yue2_audio_tokenizer"] is mmf.AUDIOCPP_PACKAGE_SETS["yue2_audio_tokenizer"]
    head = models.PRECISIONS["q8_0"]
    [mert] = models.COMPANIONS.values()
    assert {head.repo, mert.repo} == {mmf.YUE2_REPO} and {head.revision, mert.revision} == {mmf.YUE2_REVISION}
    # read from the Hugging Face tree of that commit on 2026-12-20 (the LFS oids), and the owner's files hash the same
    assert (head.size, head.sha256) == (46527328, "ab860529c61bcef0350d5e43d4291835b380e76246c48be4f26fa8839fe31ce5")
    assert (mert.size, mert.sha256) == (902283712, "35a6032ec7e8123c02becdefc7bfe10a3adb33faa8a1951dc0af864b4494b8ef")
    assert head.url() == f"https://huggingface.co/{mmf.YUE2_REPO}/resolve/{mmf.YUE2_REVISION}/{head.name}"
    assert "/resolve/main/" not in head.url() and "/resolve/main/" not in mert.url()
    # where they go: one folder, the MERT file of the head's quant beside it, as audio.cpp looks for it
    assert Path(head.target) == HEAD.package and Path(mert.target) == ac.YUE2_MERT
    assert Path(head.target).parent == Path(mert.target).parent
    assert "Q8_0" in head.name and "Q8_0" in mert.name
    assert models.LICENCE["key"] == ac.YUE2_AUDIO_TOKENIZER_LICENCE == "cc-by-nc-4.0"
    assert models.display_name_of() == "YuE2 audio tokenizer for audio.cpp"


def test_the_download_names_both_files_and_their_sizes_until_they_are_in_place_and_wants_no_precision_setting(tmp_path):
    models = mmf.for_package(FAMILY)
    config = {"models_dir": str(tmp_path), "precision": "q8_0"}
    assert [(f["name"], f["size_bytes"]) for f in models.missing_files(config)] == [
        ("yue2-mothersuperior-realaudio-tokenizer-v4-Q8_0.gguf", 46527328), ("MERT-v2-FullSong-Q8_0.gguf", 902283712)]
    assert models.size_bytes(config) == 46527328 + 902283712 and models.file_count(config) == 2
    # the neighbour: a file of another size than the pin is no file in place
    head = tmp_path / HEAD.package
    head.parent.mkdir(parents=True)
    head.write_bytes(b"x")
    assert models.file_count(config) == 2 and len(models.missing_files(config)) == 2        # a short file is missing
    settings = SimpleNamespace(dpc_home_dir=tmp_path / "home", get=lambda s, k, f=None: f)
    assert models.download_config(settings) == {"models_dir": str(ac.default_models_dir(tmp_path / "home")),
                                                "precision": "q8_0",
                                                # where yue2.cpp's copies are looked for (used in place, team chat 1036)
                                                "yue2_models_dir": str(tmp_path / "home" / "models" / "music" / "yue2")}
    assert "5494 MiB" in models.purpose_of(config)   # measured live on 2026-12-21, said as measured


def test_the_engine_lists_the_package_without_a_precision_key_and_says_whether_it_is_here(tmp_path, monkeypatch):
    home = tmp_path / "dpc"
    install_binary(home)
    engine = make_engine(home)
    row = next(p for p in engine.packages() if p["family"] == FAMILY)
    assert row["setting"] is None and row["precision"] == "q8_0" and row["present"] is False
    assert row["download_name"] == "audiocpp-yue2-audio-tokenizer-models" and row["file_count"] == 2
    assert [m["name"] for m in row["missing_files"]] == ["yue2-mothersuperior-realaudio-tokenizer-v4-Q8_0.gguf",
                                                         "MERT-v2-FullSong-Q8_0.gguf"]
    assert engine.audio_tokenizer_problem() and "YuE2 audio tokenizer" in engine.audio_tokenizer_problem()
    assert str(tmp_path) not in engine.audio_tokenizer_problem()
    assert engine.package_install_info(FAMILY)["download_name"] == "audiocpp-yue2-audio-tokenizer-models"
    # the head alone is not the package: MERT must be beside it
    _tokenizer_package(ac.default_models_dir(home), mert=False)
    assert engine.audio_tokenizer_problem()
    _tokenizer_package(ac.default_models_dir(home))
    assert engine.audio_tokenizer_problem() is None


def test_a_package_that_is_not_the_pinned_file_is_named_before_a_job_uses_it(tmp_path, monkeypatch):
    home = tmp_path / "dpc"
    install_binary(home)
    engine = make_engine(home)
    _tokenizer_package(ac.default_models_dir(home), monkeypatch)
    assert engine.package_pin_problem(FAMILY, HEAD) is None
    (ac.default_models_dir(home) / ac.YUE2_MERT).write_bytes(b"another MERT of the same size!")   # not the pinned bytes
    problem = engine.package_pin_problem(FAMILY, HEAD)
    assert problem and "MERT-v2-FullSong-Q8_0.gguf" in problem and str(tmp_path) not in problem
    # the neighbour: the head altered instead
    _tokenizer_package(ac.default_models_dir(home), monkeypatch)
    (ac.default_models_dir(home) / HEAD.package).write_bytes(b"not the head")
    assert "realaudio-tokenizer" in engine.package_pin_problem(FAMILY, HEAD)


def test_a_registration_with_the_tokenizer_names_both_files_by_absolute_path_and_is_not_the_one_without_it(
        tmp_path, monkeypatch):
    home = tmp_path / "dpc"
    install_binary(home)
    engine = make_engine(home)
    models_dir = ac.default_models_dir(home)
    _package(models_dir, monkeypatch, V2)
    _stock_package(models_dir, monkeypatch)
    for backbone in (V2, STOCK):
        plain = engine.yue2_registration(backbone)
        with_tokenizer = engine.yue2_registration(backbone, audio_tokenizer=True)
        options = dict(with_tokenizer.session_options)
        assert Path(options["yue2.audio_tokenizer_gguf"]) == models_dir / HEAD.package
        assert Path(options["yue2.mert_gguf"]) == models_dir / ac.YUE2_MERT
        assert plain != with_tokenizer and with_tokenizer.session_options[:len(plain.session_options)] == plain.session_options
        assert "yue2.audio_tokenizer_gguf" not in dict(plain.session_options)
    # the 3B package keeps naming its main file and VAE beside the tokenizer
    assert {"yue2.model_gguf", "yue2.vae_gguf"} <= set(dict(engine.yue2_registration(STOCK, audio_tokenizer=True).session_options))


# -- where a same-style song runs ----------------------------------------------------------------


def _ready(yue2_problem=None, tokenizer_problem=None):
    return SimpleNamespace(yue2_problem=lambda backbone: yue2_problem if backbone == STOCK else "not this one",
                           audio_tokenizer_problem=lambda: tokenizer_problem)


@pytest.mark.parametrize("job_type,params,engine,expected", [
    (js.GENERATE_SIMILAR, {"engine": "yue2", "backbone": STOCK}, _ready(), True),
    (js.GENERATE_SIMILAR, {"engine": "yue2"}, _ready(), True),                                    # the default backbone
    (js.GENERATE_SIMILAR, {"engine": "yue2", "backbone": STOCK}, _ready(tokenizer_problem="no package"), False),
    (js.GENERATE_SIMILAR, {"engine": "yue2", "backbone": STOCK}, _ready(yue2_problem="no package"), False),
    (js.GENERATE_SIMILAR, {"engine": "yue2", "backbone": STOCK, "adapters": [{"name": "v"}]}, _ready(), True),
    (js.GENERATE_SIMILAR, {"engine": "yue2", "backbone": STOCK, "adapters": [{"name": "a"}, {"name": "b"}]}, _ready(), False),
    (js.GENERATE_SIMILAR, {"engine": "yue2", "backbone": STOCK}, SimpleNamespace(yue2_problem=lambda b: None), False),
    (js.GENERATE_SIMILAR, {"engine": "yue2", "backbone": STOCK}, None, False),                    # no audio.cpp here
    (js.GENERATE_SIMILAR, {"engine": "yue2", "backbone": V2}, _ready(), True),                    # only audio.cpp has it
    (js.GENERATE_SIMILAR, {"engine": "yue2", "backbone": "rs-tw"}, _ready(), False),             # yue2.cpp's own
    (js.GENERATE_SIMILAR, {"engine": "acestep"}, _ready(), False),
    (js.GENERATE_FROM_LYRICS, {"engine": "yue2", "backbone": STOCK}, _ready(tokenizer_problem="no package"), True),
], ids=["stock", "default backbone", "no tokenizer package", "no 3B package", "one adapter", "two adapters", "no report",
        "no audio.cpp", "rs-ftw", "rs-tw", "acestep", "from lyrics needs no tokenizer"])
def test_a_same_style_song_goes_to_audio_cpp_only_when_both_its_packages_are_here(job_type, params, engine, expected):
    assert yue2_on_audiocpp(job_type, params, engine) is expected


# -- the report, the door and the runner say the same --------------------------------------------


def _engine_at(tmp_path, monkeypatch, tokenizer=True, stock=True, rs_ftw=False, mert=True):
    home = tmp_path / "dpc"
    install_binary(home)
    engine = make_engine(home)
    models_dir = ac.default_models_dir(home)
    if stock:
        _stock_package(models_dir, monkeypatch)
    if rs_ftw:
        _package(models_dir, monkeypatch, V2)
    if tokenizer:
        _tokenizer_package(models_dir, monkeypatch, mert=mert)
    return home, engine


def _yue2_cpp(kind, files=None):
    """yue2.cpp as a stand-in: not installed, installed with its audio tokenizer, or installed without it (the engine's
    own refusal names a folder on this machine). `files` names the backbone files it holds, None: it does not say."""
    state = "not_installed" if kind == "absent" else "stopped"
    problem = None if kind != "no tokenizer" else (
        "the audio tokenizer is missing in C:\\Users\\<user>\\models (looked for yue2-mothersuperior-realaudio-tokenizer"
        "-v4-Q8_0.gguf)")
    own = SimpleNamespace(status=lambda: EngineStatus(state=state, reason=f"yue2.cpp {state}", supervised=True),
                          tokenizer_problem=lambda: problem)
    if files is not None:
        own.form_info = lambda: {"backbones": {b: {"present": b in files, "file": b + ".gguf",
                                                   "reason": None if b in files else f"C:/Users/<user>/{b}.gguf is missing"}
                                               for b in js.YUE2_CPP_BACKBONES}}
    return own


def _caps_with(engine, cpp, files=None, ffmpeg=True):
    stopped = lambda: EngineStatus(state="stopped", reason="ok", supervised=True)  # noqa: E731
    return MusicCapabilities(engines={js.ENGINE_YUE2: _yue2_cpp(cpp, files), js.ENGINE_ACESTEP: stopped, ac.KEY: engine},
                             ffmpeg_probe=lambda: ffmpeg)


TABLE = list(itertools.product(("absent", "no tokenizer", "with tokenizer"), (True, False), (True, False), (True, False)))


def _expected(backbone, cpp, tokenizer, stock, rs_ftw):
    if backbone == V2:
        return tokenizer and rs_ftw                 # only audio.cpp sings an RS-FTW backbone
    if backbone == "rs-tw":
        return cpp == "with tokenizer"              # a yue2.cpp backbone: yue2.cpp alone
    return (tokenizer and stock) or cpp == "with tokenizer"


@pytest.mark.parametrize("cpp,tokenizer,stock,rs_ftw", TABLE,
                         ids=[f"cpp {c}, tokenizer {int(a)}, 3b {int(b)}, rs {int(d)}" for c, a, b, d in TABLE])
def test_one_rule_decides_a_same_style_song_at_the_door_in_the_report_and_in_the_runner(
        tmp_path, monkeypatch, cpp, tokenizer, stock, rs_ftw):
    _home, engine = _engine_at(tmp_path, monkeypatch, tokenizer, stock, rs_ftw)
    caps = _caps_with(engine, cpp)
    by_backbone = caps.song_features()["same_style"]["same_style_by_backbone"]
    assert list(by_backbone) == list(js.YUE2_BACKBONES)
    for backbone in (STOCK, V2, "rs-tw"):
        params = {"engine": "yue2", "backbone": backbone}
        ok = _expected(backbone, cpp, tokenizer, stock, rs_ftw)
        got = caps.song_engine_status(js.GENERATE_SIMILAR, js.ENGINE_YUE2, needs_audio=False, params=params)
        assert (got["status"] == "supported") is ok, (backbone, got)
        assert (caps.unsupported_reason(js.GENERATE_SIMILAR, params) is None) is ok       # the door
        assert by_backbone[backbone] == got                                               # the report, per backbone
        assert "C:\\" not in got["reason"] and str(tmp_path) not in got["reason"] and "<user>" not in got["reason"]
        # the runner takes the same road: audio.cpp exactly when audio.cpp can, whatever else yue2.cpp could do
        on_audio = yue2_on_audiocpp(js.GENERATE_SIMILAR, params, engine)
        assert on_audio is (backbone == V2 or (backbone == STOCK and tokenizer and stock))
        if ok:
            assert ("on audio.cpp" in got["reason"] or "audio.cpp (the default" in got["reason"]) is on_audio
            assert ("yue2.cpp (the default" in got["reason"]) is (not on_audio)             # it says where it runs


@pytest.mark.parametrize("cpp,tokenizer,stock,rs_ftw,backbone,words", [
    ("absent", False, True, False, STOCK, ["audio tokenizer"]),         # a 3B package alone does not make it supported
    ("absent", True, False, True, STOCK, ["3B"]),                       # the tokenizer and RS-FTW are not a 3B package
    ("absent", False, False, True, V2, ["audio tokenizer"]),
    ("with tokenizer", False, True, False, V2, ["audio tokenizer"]),    # yue2.cpp cannot sing an RS-FTW backbone
    ("no tokenizer", False, True, False, STOCK, ["audio tokenizer", "yue2.cpp"]),
], ids=["no tokenizer package", "RS-FTW package is no 3B", "rs-ftw without the tokenizer",
        "rs-ftw refused though yue2.cpp is here", "neither has the tokenizer"])
def test_the_refusal_names_what_is_missing_and_no_folder_of_this_machine(
        tmp_path, monkeypatch, cpp, tokenizer, stock, rs_ftw, backbone, words):
    _home, engine = _engine_at(tmp_path, monkeypatch, tokenizer, stock, rs_ftw)
    reason = _caps_with(engine, cpp).unsupported_reason(js.GENERATE_SIMILAR, {"engine": "yue2", "backbone": backbone})
    assert reason and all(w in reason for w in words), reason
    assert "C:\\" not in reason and "<user>" not in reason and tmp_path.name not in reason
    assert "acestep" not in reason.lower()       # ACE-Step's same style is withdrawn (2026-12-21): no second choice


def test_a_tokenizer_with_no_mert_beside_it_is_no_tokenizer(tmp_path, monkeypatch):
    _home, engine = _engine_at(tmp_path, monkeypatch, tokenizer=True, mert=False)
    reason = _caps_with(engine, "absent").unsupported_reason(js.GENERATE_SIMILAR, {"engine": "yue2"})
    assert reason and "YuE2 audio tokenizer" in reason
    assert yue2_on_audiocpp(js.GENERATE_SIMILAR, {"engine": "yue2", "backbone": STOCK}, engine) is False


def test_without_audio_cpp_the_report_says_what_it_said_before(tmp_path):
    caps = MusicCapabilities(engines={js.ENGINE_YUE2: _yue2_cpp("no tokenizer"),
                                      js.ENGINE_ACESTEP: lambda: EngineStatus(state="stopped", reason="ok")},
                             ffmpeg_probe=lambda: True)
    reason = caps.unsupported_reason(js.GENERATE_SIMILAR, {"engine": "yue2"})
    assert reason.startswith("yue2.cpp same style: ") and "audio tokenizer is missing" in reason
    assert "audio.cpp" not in reason.split(";")[0] and "C:" not in reason
    assert "yue2.cpp (the default" in _caps_with(SimpleNamespace(), "with tokenizer").song_engine_status(
        js.GENERATE_SIMILAR, js.ENGINE_YUE2, needs_audio=False)["reason"]


def test_a_yue2_cpp_backbone_file_that_is_missing_refuses_its_same_style_song(tmp_path, monkeypatch):
    _home, engine = _engine_at(tmp_path, monkeypatch, tokenizer=False, stock=False)
    caps = _caps_with(engine, "with tokenizer", files=())
    got = caps.song_features()["same_style"]["same_style_by_backbone"]
    assert got["rs-tw"]["status"] == "unsupported" and "rs-tw backbone file is not in its models folder" in got["rs-tw"]["reason"]
    assert "C:" not in got["rs-tw"]["reason"] and "<user>" not in got["rs-tw"]["reason"]
    ok = _caps_with(engine, "with tokenizer", files=("rs-tw", STOCK)).song_features()["same_style"]["same_style_by_backbone"]
    assert ok["rs-tw"]["status"] == "supported" and ok[STOCK]["status"] == "supported"


def test_the_stock_verdict_is_a_copy_not_the_same_style_engines_own_dict(tmp_path, monkeypatch):
    _home, engine = _engine_at(tmp_path, monkeypatch)
    report = _caps_with(engine, "with tokenizer").song_features()["same_style"]
    stock, engines = report["same_style_by_backbone"][STOCK], report["same_style_engines"]["yue2"]
    assert stock == engines and stock is not engines
    stock["status"] = "changed"
    assert engines["status"] == "supported"
    assert report["same_style_by_backbone"]["rs-tw"] is not stock


def test_no_ffmpeg_refuses_every_backbone_and_the_default_engine_keeps_following_the_report(tmp_path, monkeypatch):
    _home, engine = _engine_at(tmp_path, monkeypatch, rs_ftw=True)
    caps = _caps_with(engine, "absent", ffmpeg=False)
    got = caps.song_features()["same_style"]
    assert all(v["status"] == "unsupported" and "ffmpeg" in v["reason"] for v in got["same_style_by_backbone"].values())
    ready = _caps_with(engine, "absent").song_features()["same_style"]
    assert ready["status"] == "supported" and ready["default_engine"] == "yue2" and ready["fallback_engine"] is None


# -- the request ---------------------------------------------------------------------------------


def test_the_body_opens_on_the_codes_and_counts_them_in_both_bounds():
    view = {"style": "folk", "lyrics": "la", "backbone": STOCK, "cot": "off", "duration_s": 40.0}
    body = json.loads(build_yue2_audiocpp_body(view, 7, min_tokens=500, max_tokens=1000, prefix=[3, 1, 2],
                                               guidance_scale=2.0))
    req = body["request"]
    assert body["model"] == "yue2-stock" and req["guidance_scale"] == 2.0 and req["seed"] == 7
    assert req["options"]["semantic_prefix"] == [3, 1, 2] and req["options"]["cot"] == "off"
    assert (req["options"]["semantic_min_tokens"], req["options"]["semantic_max_tokens"]) == (500, 1000)
    # the neighbour: a from-text body has none of it
    plain = json.loads(build_yue2_audiocpp_body(dict(view, cot="full"), 7))["request"]
    assert "guidance_scale" not in plain and "semantic_prefix" not in plain["options"]


def test_the_section_is_cut_into_its_own_wav_on_whole_frames(tmp_path):
    src = tmp_path / "src.wav"
    re_.write_wav_s24(src, [__import__("numpy").linspace(-0.5, 0.5, 48000 * 14).reshape(-1, 1).repeat(2, axis=1)
                            .astype("float32")], rate=48000, channels=2)
    out = tmp_path / "section.wav"
    assert similar.write_section(src, 2.0, 12.0, out) == 10.0
    cut, whole = re_.read_pcm(out), re_.read_pcm(src)
    assert (cut.frames, cut.rate, cut.channels) == (480000, 48000, 2)
    assert abs(float(cut.data[0, 0]) - float(whole.data[96000, 0])) < 1e-6      # it starts where the section starts
    # the neighbour: a section that runs past the end is cut at the end, one with nothing in it is refused
    assert similar.write_section(src, 10.0, 20.0, tmp_path / "tail.wav") == 4.0
    with pytest.raises(ValueError):
        similar.write_section(src, 13.5, 20.0, tmp_path / "none.wav")


# -- the run -------------------------------------------------------------------------------------


async def _run(tmp_path, monkeypatch, backbone=STOCK, params=None, whisper=None, pinned=True, jobs=1, tokenizer=True,
               rs_ftw=None, modes="yue2"):
    """Same-style jobs on a real `AudioCppServer` against the fake, one per entry of `jobs` (an int, or a list of params
    to add): returns what a test reads afterwards."""
    from dpc_client_core.music.identity import MediaTools
    from dpc_client_core.music.library import MusicLibrary
    rec = tmp_path / "rec"
    fake_env(monkeypatch, rec, modes)
    monkeypatch.setattr(mp_prov, "_DEVICE_CACHE", {"gpu": "Test GPU", "driver": "580.0", "source": "test"})
    without_tools(monkeypatch)
    home = tmp_path / "dpc"
    install_binary(home)
    engine = make_engine(home)
    models_dir = ac.default_models_dir(home)
    if backbone == STOCK:
        _stock_package(models_dir, monkeypatch if pinned else None)
    else:
        _package(models_dir, monkeypatch if pinned else None, backbone)
    if tokenizer:
        _tokenizer_package(models_dir, monkeypatch if pinned else None)
    stopped = lambda: EngineStatus(state="stopped", reason="ok", supervised=True)  # noqa: E731
    caps = MusicCapabilities(engines={js.ENGINE_YUE2: stopped, js.ENGINE_ACESTEP: stopped, ac.KEY: engine},
                             ffmpeg_probe=lambda: True)
    svc = Service(home)
    store = MusicJobStore(home, capabilities=caps)
    store.open()
    library = MusicLibrary(home, tools=MediaTools(ffmpeg=None, ffprobe=None), save_delay_s=0.01)
    await library.open()
    qa_asked = []
    runner = _runner(store, engine, svc, home, qa_asked)
    runner._decode_control = fake_decoder
    runner._transcribe = whisper
    runner._transcribe_needs_card = lambda: False

    async def the_library():
        return library
    runner._library = the_library
    try:
        entry = await library.register_generated(str(write_base(home / "music" / "Night Drive.wav", SOURCE_S)),
                                                 job_id="job_" + "1" * 16, lineage={"variant": 1})
        source = {"kind": "local", "content_hash": entry["content_hash"], "duration_s": SOURCE_S, "title": "Night Drive"}
        made = []
        for extra in (jobs if isinstance(jobs, list) else [{}] * jobs):
            ask = {"caption": "russian rock, male vocal", "variants": 2, "seed": 5, "duration_s": 30,
                   "source_section": {"start_s": 2.04, "end_s": 12.04}, "engine": "yue2", "backbone": backbone,
                   **(params or {}), **extra}
            job = store.create_job(js.GENERATE_SIMILAR, ask, track_id=entry["id"], base_version_id=VERSION, source=source)
            made.append(job)
            if job["state"] != js.QUEUED:
                continue
            stubs = _flac_stubs()
            with stubs[0], stubs[1]:
                await runner.run_job(job["id"])
        done = [store.get_job(j["id"]) for j in made]
        return SimpleNamespace(rec=rec, store=store, jobs=done, job=done[0], engine=engine, library=library, home=home,
                               runs=_recorded(rec, "tasks-run"), starts=starts(rec), qa_asked=qa_asked)
    finally:
        await engine.shutdown()
        await library.stop()
        await svc.stop_music_library()


def _takes(got, job=None):
    job = job or got.job
    return sorted(got.store.list_takes(job["id"]), key=lambda t: t["variant"])


def _flac(take) -> Path:
    return Path(url2pathname(urlparse(take["file"]["uri"]).path))


@pytest.mark.asyncio
async def test_a_stock_same_style_song_takes_its_codes_from_the_tokenizer_then_opens_on_them_on_one_start(
        tmp_path, monkeypatch):
    got = await _run(tmp_path, monkeypatch)
    assert got.job["state"] == js.REVIEW, got.job.get("state_reason")
    # One start of the server registers the 3B package with the tokenizer named in its session; no yue2.cpp.
    [start] = got.starts
    [reg] = [m for m in start["config"]["models"] if m["family"] == "yue2"]
    assert reg["id"] == "yue2-stock"
    options = reg["session_options"]
    assert Path(options["yue2.audio_tokenizer_gguf"]) == ac.default_models_dir(got.home) / HEAD.package
    assert Path(options["yue2.mert_gguf"]) == ac.default_models_dir(got.home) / ac.YUE2_MERT
    assert options["yue2.model_gguf"] == "yue2-3b-q8_0.gguf"          # the package's own files stay named beside them
    # The tokenizer run comes first: the section alone, its own WAV, no audio back.
    tokenize, v1, v2 = got.runs
    assert tokenize["model"] == "yue2-stock" and tokenize["request"]["options"]["stop_after"] == "prefix"
    assert tokenize["request"]["options"]["style"] == "russian rock, male vocal"
    section_wav = Path(tokenize["request"]["options"]["semantic_prefix_audio"])
    assert section_wav.name == "section.wav" and not section_wav.exists()      # the scratch folder is removed
    assert "audio" not in tokenize["request"]
    # Each variant opens on those codes: 10 s at 25 a second, counted in the floor and the cap.
    codes = json.loads(got.store.read_payload(got.job["id"], "tokenize.result.json"))
    assert len(codes["codes"].split(",")) == 250 and codes["engine"] == "audio.cpp"
    assert codes["section"]["start_s"] == 2.04 and codes["tokenizer"]["sha256"].startswith("sha256:")
    for i, run in enumerate((v1, v2)):
        req = run["request"]
        assert run["model"] == "yue2-stock" and req["seed"] == variant_seed(5, i) and req["num_inference_steps"] == 32
        assert ",".join(str(c) for c in req["options"]["semantic_prefix"]) == codes["codes"]
        assert req["options"]["cot"] == "off" and req["guidance_scale"] == 2.0 and "abc" not in req["options"]
        assert req["options"]["semantic_min_tokens"] == 250 + 250      # the section and 10 s of new music
        assert req["options"]["semantic_max_tokens"] == 1000           # the section and the 30 s new part
        assert req["options"]["style"] == "russian rock, male vocal" and req["lyrics"] == ""
    names = [p["name"] for p in got.job["payloads"]]
    assert names == ["song.request.json", "describe.result.json", "tokenize.result.json", "run.v1.request.json",
                     "run.v2.request.json", "run.v1.result.json", "run.v2.result.json"]
    # The takes: audio.cpp's, the section cut off, the new part a cap.
    takes = _takes(got)
    assert [(t["variant"], t["engine"], t["title"]) for t in takes] == [
        (1, "audio.cpp", "Same style as Night Drive (v1)"), (2, "audio.cpp", "Same style as Night Drive (v2)")]
    rate, channels, frames, _first = _wav_in(_flac(takes[0]))
    assert (rate, channels, frames) == (48000, 2, (1000 - 250) * 1920)          # the section's 10 s are cut off
    assert [(q["requested_s"], q["length_mode"]) for q in got.qa_asked] == [(30.0, "cap")] * 2
    side = sidecar_of(takes[0])
    song = side["song"]
    assert side["relation"] == "same style as" and side["engine"] == "audio.cpp" and side["task_type"] == "text2music"
    assert song["codes"]["count"] == 250 and song["codes"]["kept_across_jobs"] is False
    assert "audio.cpp" in song["codes"]["by"] and song["prompt_cut"]["section_s"] == 10.0 and song["cfg_scale"] == 2.0
    assert "audio.cpp semantic_prefix" in song["reference_role"] and "not verified" in song["reference_role"]
    assert song["length"]["semantic_min_tokens"] == 500 and song["length"]["semantic_max_tokens"] == 1000
    assert {"tokenize.result.json", "describe.result.json"} <= set(side["payloads"])
    # The record names the whole render's codes (the section's included), and the tokenizer and MERT with their licence.
    assert side["semantic_tokens_count"] == 1000 and side["semantic_tokens"].split(",")[:250] == codes["codes"].split(",")
    models = {m["role"]: m for m in side["models"]}
    assert {"model", "vae", "audio_tokenizer", "mert"} <= set(models)
    assert models["audio_tokenizer"]["file"] == "yue2-mothersuperior-realaudio-tokenizer-v4-Q8_0.gguf"
    assert models["mert"]["licence"] == "cc-by-nc-4.0" and models["mert"]["source_url"].endswith("MERT-v2-FullSong-Q8_0.gguf")
    assert models["audio_tokenizer"]["sha256"].startswith("sha256:") and models["mert"]["file"] == "MERT-v2-FullSong-Q8_0.gguf"
    assert side["licence"]["non_commercial"] is True
    weights = [c["name"] for c in side["licence"]["components"] if c["role"] == "weights"]
    assert any(n.startswith("YuE2 audio tokenizer") for n in weights) and any(n.startswith("MERT-v2-FullSong") for n in weights)
    lineage = got.library.get_entry(takes[0]["library_track_id"])["source"]["lineage"]
    assert lineage["engine"] == "audio.cpp" and lineage["relation"] == "same style as"


@pytest.mark.asyncio
async def test_a_second_job_on_the_same_section_reads_the_kept_codes_and_another_section_is_tokenized_again(
        tmp_path, monkeypatch):
    other = {"source_section": {"start_s": 0.0, "end_s": 10.0}}   # 2.04 s earlier: not a whole number of periods
    got = await _run(tmp_path, monkeypatch, params={"variants": 1}, jobs=[{}, {}, other])
    first, again, different = got.jobs
    assert [j["state"] for j in got.jobs] == [js.REVIEW] * 3, [j.get("state_reason") for j in got.jobs]
    stops = [r for r in got.runs if r["request"]["options"].get("stop_after") == "prefix"]
    assert len(stops) == 2 and len(got.runs) == 5       # job 2 reads the kept codes; job 3's section is another WAV
    kept = sidecar_of(_takes(got, again)[0])["song"]["codes"]
    assert kept["kept_across_jobs"] is True
    assert sidecar_of(_takes(got, different)[0])["song"]["codes"]["kept_across_jobs"] is False
    one = json.loads(got.store.read_payload(first["id"], "tokenize.result.json"))["codes"]
    two = json.loads(got.store.read_payload(again["id"], "tokenize.result.json"))["codes"]
    three = json.loads(got.store.read_payload(different["id"], "tokenize.result.json"))["codes"]
    assert one == two and one != three                  # the codes follow the audio the section holds


@pytest.mark.asyncio
async def test_an_rs_ftw_same_style_song_runs_the_same_way_with_only_the_tokenizer_in_its_session(tmp_path, monkeypatch):
    got = await _run(tmp_path, monkeypatch, backbone=V2, params={"variants": 1})
    assert got.job["state"] == js.REVIEW, got.job.get("state_reason")
    [start] = got.starts
    [reg] = [m for m in start["config"]["models"] if m["family"] == "yue2"]
    assert reg["id"] == f"yue2-{V2}" and set(reg["session_options"]) == {"yue2.audio_tokenizer_gguf", "yue2.mert_gguf"}
    tokenize, run = got.runs
    assert tokenize["model"] == run["model"] == f"yue2-{V2}"
    assert len(run["request"]["options"]["semantic_prefix"]) == 250
    side = sidecar_of(_takes(got)[0])
    assert side["backbone"] == V2 and side["engine"] == "audio.cpp"
    assert [m["role"] for m in side["models"]] == ["model", "audio_tokenizer", "mert"]   # no VAE file beside an RS-FTW package
    assert side["licence"]["non_commercial"] is True


@pytest.mark.asyncio
async def test_a_job_with_lyrics_sings_the_sections_words_first_and_each_take_is_heard_and_cut_at_the_first_line(
        tmp_path, monkeypatch):
    whisper = _Whisper(section={1: "Я помню старый мост"},
                       takes={1: _words(("белый", 0.5), ("снег", 0.7), ("ложится", 0.9), ("тихо", 1.1))})
    got = await _run(tmp_path, monkeypatch, params={"variants": 1, "lyrics_mode": "new", "lyrics": LYRICS},
                     whisper=whisper)
    assert got.job["state"] == js.REVIEW, got.job.get("state_reason")
    assert [c[0] for c in whisper.calls] == ["section.w1.heard.wav.part", "take.v1.heard.wav.part"]
    tokenize, run = got.runs
    assert tokenize["request"]["lyrics"] == ""                       # the tokenizer is not asked for words
    assert run["request"]["lyrics"] == "[verse]\nЯ помню старый мост\n\n" + "\n".join(LYRICS)
    [take] = _takes(got)
    song = sidecar_of(take)["song"]
    assert song["section_words"]["status"] == "done" and song["section_words"]["lines"] == 1
    assert song["prompt_cut"]["cut_s"] == 10.2 and song["prompt_cut"]["fell_back"] is False
    assert song["prompt_cut"]["first_line_at_s"] == 10.5
    rate, _channels, frames, _first = _wav_in(_flac(take))
    assert frames == round((40.0 - 10.2) * rate)                     # cut 0.3 s before the first line, not at 10.0 s
    heard = take["qc"]["lyrics_heard"]
    assert (heard["heard"], heard["total"]) == (4, 13)
    assert qc_.rank_takes([take], qc_.ranking_state_for([take], None, False)) == [take["id"]]
    left = list((got.home / "music" / "generated" / got.job["id"]).glob("*.part"))
    assert left == []                                                # what Whisper heard and the WAVs are removed


@pytest.mark.asyncio
async def test_without_whisper_the_takes_are_cut_at_the_sections_length_and_say_why(tmp_path, monkeypatch):
    got = await _run(tmp_path, monkeypatch, params={"variants": 1, "lyrics_mode": "new", "lyrics": LYRICS})
    assert got.job["state"] == js.REVIEW, got.job.get("state_reason")
    [take] = _takes(got)
    song = sidecar_of(take)["song"]
    assert song["prompt_cut"]["fell_back"] is True and song["prompt_cut"]["cut_s"] == 10.0
    assert "no local Whisper" in song["prompt_cut"]["at"] and song["section_words"]["status"] == "skipped"
    assert _wav_in(_flac(take))[2] == 30 * 48000
    run = got.runs[-1]
    assert run["request"]["lyrics"] == "\n".join(LYRICS)             # the lyrics go as they are


@pytest.mark.asyncio
async def test_a_package_that_is_not_the_pinned_one_fails_the_job_before_the_server_starts(tmp_path, monkeypatch):
    got = await _run(tmp_path, monkeypatch, pinned=False)
    assert got.job["state"] == js.FAILED, got.job.get("state_reason")
    assert got.runs == [] and got.starts == []                       # no server start, no tokenizer run
    assert "differs from the one DPC pins" in got.job["state_reason"] and str(tmp_path) not in got.job["state_reason"]


@pytest.mark.asyncio
@pytest.mark.parametrize("backbone", [STOCK, V2])
async def test_a_job_proposed_without_the_tokenizer_is_refused_at_the_door_with_the_reason(tmp_path, monkeypatch, backbone):
    got = await _run(tmp_path, monkeypatch, backbone=backbone, tokenizer=False)
    reason = got.job["state_reason"] or ""
    assert got.job["state"] == js.UNSUPPORTED and "audio tokenizer" in reason, got.job
    assert got.starts == [] and got.runs == [] and str(tmp_path) not in reason and "C:" not in reason
