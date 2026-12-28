"""Music Flamingo 2601 Q8_0 as an audio.cpp package (ADR-058; the describer, `[music] describe_alias audiocpp`): the audio
model Describe source and same style listen with when audio.cpp is the describer. Pinned by repository, commit, sha256 and
size, read from the Hugging Face API on 2026-12-20 (the sha256 is the LFS oid of the file in audio-cpp/Audio-Flamingo-GGUF);
offered for download through the consent dialog as `audiocpp-music-flamingo-2601-models` with the NVIDIA OneWay Noncommercial
License (non-commercial research use only), listed in the engine settings' packages table and registered on the music
server beside the other packages. One precision (audio.cpp publishes this checkpoint at Q8_0 only), so no `[music]` key
chooses it; its VRAM is unmeasured and the dialog says so.

Nothing is downloaded: the pin is read, and a package file is a sparse file of the pinned size.
"""

import re
from types import SimpleNamespace

import pytest

from dpc_client_core import model_download_service as mds
from dpc_client_core.managers import music_model_fetcher as mmf
from dpc_client_core.music import audiocpp as ac
from tests._stand_in_files import put_stand_in
from tests.test_the_audio_cpp_server_is_started_by_dpc_and_unloads_its_model_when_it_lets_go_of_the_card import (
    install_binary, make_engine,
)

KEY = "audiocpp-music-flamingo-2601-models"
FAMILY = "music_flamingo_2601"
FILE = "Audio-Flamingo-GGUF/music-flamingo-2601-q8_0.gguf"
SIZE = 9312778080
SHA = "a0ed853b8dee8c932d17976f345a3161a887042e4b246f3a542d6bb86c5e2e34"
SET = mmf.AUDIOCPP_MUSIC_FLAMINGO_2601_MODELS


def _engine(tmp_path):
    home = tmp_path / "dpc"
    install_binary(home)
    return home, make_engine(home)


def _put(home, size):
    path = ac.default_models_dir(home) / FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    put_stand_in(path, size)
    return path


def _row(engine):
    return next(r for r in engine.packages() if r["family"] == FAMILY)


def test_it_is_pinned_at_the_commit_the_hugging_face_api_gave():
    [(precision, f)] = SET.PRECISIONS.items()
    assert precision == "q8_0" == f.role
    assert f.repo == "audio-cpp/Audio-Flamingo-GGUF"
    assert f.revision == "66729357574c7bbe27667620ce23dc17b0397035"
    assert f.name == "music-flamingo-2601-q8_0.gguf" and f.target == FILE == ac.MUSIC_FLAMINGO_PACKAGE.as_posix()
    assert f.size == SIZE and f.sha256 == SHA
    assert f.url() == f"https://huggingface.co/{f.repo}/resolve/{f.revision}/{f.name}"
    assert "/resolve/main/" not in f.url()
    # the neighbours: the set is where the fetcher, the download service and the engine look for it
    assert SET.DOWNLOAD_NAME == KEY and mds._OTHER_DOWNLOADS[KEY] is SET
    assert mmf.for_package(FAMILY) is SET is mmf.SETS[FAMILY]
    assert mmf.AUDIOCPP_PACKAGE_SETS[FAMILY] is SET
    assert ac.package_source_url(FAMILY, "q8_0") == f"https://huggingface.co/{f.repo}/blob/{f.revision}/{f.name}"


def test_its_name_is_one_the_front_end_picks_up_and_the_dialog_says_what_it_is():
    assert re.fullmatch(r"^audiocpp-[a-z0-9][a-z0-9.-]*-models$", KEY)
    assert SET.display_name_of() == "Music Flamingo 2601 for audio.cpp"
    assert SET.display_name_of({"precision": "f16"}) == "Music Flamingo 2601 for audio.cpp"   # one precision only
    purpose = SET.purpose_of()
    assert "Describe source" in purpose and "same style" in purpose
    assert "10418 MiB" in purpose and "unmeasured" not in purpose      # measured live on 2026-12-21
    assert "10.25 GiB" in purpose                                       # the declared 10500 MiB, as the dialog says sizes
    assert "llama-server" not in SET.CONSEQUENCE_IF_DECLINED
    assert "Describe source" in SET.CONSEQUENCE_IF_DECLINED


def test_its_licence_says_non_commercial_and_the_page_is_the_card_at_the_pinned_revision():
    assert SET.LICENCE["key"] == "nvidia-oneway-noncommercial" == ac.package_licence(FAMILY) == ac.MUSIC_FLAMINGO_LICENCE
    assert "non-commercial" in SET.LICENCE["note"] and "NVIDIA OneWay Noncommercial License" in SET.LICENCE["note"]
    assert SET.LICENCE["url"] == ("https://huggingface.co/nvidia/music-flamingo-2601-hf/blob/"
                                  "6b5be086d52f65a1e204cb0faf70bf54e2741ecd/README.md")
    assert ac.package_licence_url(FAMILY) == SET.LICENCE["url"]
    # a neighbour that is commercial must not read as this one: the other audio.cpp packages keep their own licences
    assert "non-commercial" not in mmf.AUDIOCPP_WHISPER_LARGE_V3_TURBO_MODELS.LICENCE["note"]


def test_it_has_one_precision_and_so_no_setting():
    assert not hasattr(ac.AudioCppConfig, "music_flamingo_precision")
    settings = SimpleNamespace(get=lambda s, k, f=None: "f16" if k.endswith("_precision") else f, dpc_home_dir="x")
    assert SET.download_config(settings)["precision"] == "q8_0"   # whatever any other `_precision` says


def test_the_row_the_registration_and_the_problem(tmp_path):
    home, engine = _engine(tmp_path)
    row = _row(engine)
    assert row["name"] == "Music Flamingo 2601" and row["setting"] is None and row["precision"] == "q8_0"
    assert row["download_name"] == KEY and row["present"] is False and row["licence"]["key"] == SET.LICENCE["key"]
    assert row["precisions"][0]["size_bytes"] == SIZE and row["precisions"][0]["vram_mib"] == 10500
    reg = engine.music_flamingo_registration()
    assert (reg.id, reg.family, reg.task) == ("music_flamingo_2601", "audio_flamingo", "asr")
    assert reg.path == ac.default_models_dir(home) / FILE
    assert "no Music Flamingo 2601 package (Q8_0)" in engine.music_flamingo_problem()
    _put(home, SIZE)
    assert engine.music_flamingo_problem() is None and _row(engine)["present"] is True
    # the neighbouring sizes are not a complete package: shown as missing, never offered as present
    for size in (SIZE - 1, SIZE + 1):
        _put(home, size)
        assert _row(engine)["present"] is False


def test_without_the_server_the_problem_is_the_servers_and_names_no_path(tmp_path):
    home = tmp_path / "dpc"
    engine = make_engine(home)                      # no binary installed
    _put(home, SIZE)
    problem = engine.music_flamingo_problem()
    assert "audio.cpp is not installed" in problem and str(tmp_path) not in problem


def test_the_music_server_registers_it_when_it_is_here_and_the_fetcher_lists_what_is_missing(tmp_path):
    home, engine = _engine(tmp_path)
    assert FAMILY not in {m.id for m in engine._models_for_start()}
    _put(home, SIZE)
    registered = {m.id: m for m in engine._models_for_start()}
    assert registered[FAMILY].family == "audio_flamingo" and registered[FAMILY].task == "asr"
    assert registered[FAMILY].as_config()["lazy"] is True              # it loads at its first run, not at the start
    assert SET.missing_files({"models_dir": str(ac.default_models_dir(home)), "precision": "q8_0"}) == []
    _put(home, SIZE - 1)       # of another size: the fetcher offers it again (a run refuses it by its hash, `package_pin_problem`)
    assert SET.missing_files({"models_dir": str(ac.default_models_dir(home)), "precision": "q8_0"}) == [
        {"name": "music-flamingo-2601-q8_0.gguf", "size_bytes": SIZE}]


def test_the_install_line_names_the_download_and_the_dialog_is_offered_for_it(tmp_path):
    home, engine = _engine(tmp_path)
    info = engine.package_install_info(FAMILY)
    assert info == {"binary_present": True, "model_files_present": False, "download_name": KEY}
    _put(home, SIZE)
    assert engine.package_install_info(FAMILY)["model_files_present"] is True
    assert KEY in set(mds._OTHER_DOWNLOADS)


@pytest.mark.parametrize("name", ["music-flamingo-2601", "music_flamingo_2601", "audiocpp-music-flamingo-models",
                                  "audiocpp-audio-flamingo-models"])
def test_a_word_that_is_not_the_download_name_is_not_a_download(name):
    assert name not in mds._OTHER_DOWNLOADS
