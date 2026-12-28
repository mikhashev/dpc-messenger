"""Whisper large-v3-turbo Q8_0 as an audio.cpp package (Mike's call, DPC Project team chat 936-942, 2026-12-20): the model
the voice provider `local_whisper` hears with when audio.cpp is here. Pinned by repository, commit, sha256 and size, read
from the Hugging Face API on 2026-12-20 (the sha256 is the LFS oid, and the file on the owner's node hashes to it);
offered for download through the consent dialog as `audiocpp-whisper-large-v3-turbo-models`, listed in the engine
settings' packages table, never registered on the music server. One precision, so no `[music]` key chooses it.

Nothing is downloaded: the pin is read, and a package file is a sparse file of the pinned size.
"""

from types import SimpleNamespace

import pytest

from dpc_client_core import model_download_service as mds
from dpc_client_core.managers import music_model_fetcher as mmf
from dpc_client_core.music import audiocpp as ac
from tests._stand_in_files import put_stand_in
from tests.test_the_audio_cpp_server_is_started_by_dpc_and_unloads_its_model_when_it_lets_go_of_the_card import (
    install_binary, make_engine,
)

KEY = "audiocpp-whisper-large-v3-turbo-models"
FILE = "whisper-large-v3-turbo-GGUF/whisper-large-v3-turbo-q8_0.gguf"
SIZE = 934337536
SHA = "434011140e91986a1964ca43bbab8568db40f7d53ffe7928daca94fb651c82b3"
SET = mmf.AUDIOCPP_WHISPER_LARGE_V3_TURBO_MODELS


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
    return next(r for r in engine.packages() if r["family"] == "whisper_large_v3_turbo")


def test_it_is_pinned_at_the_commit_the_hugging_face_api_gave():
    [(precision, f)] = SET.PRECISIONS.items()
    assert precision == "q8_0" == f.role
    assert f.repo == "amx-community/whisper-large-v3-turbo-GGUF"
    assert f.revision == "f9fa6fb36f38952b8d7fcce6e2272ae7429c78ea"
    assert f.name == "whisper-large-v3-turbo-q8_0.gguf" and f.target == FILE == ac.WHISPER_PACKAGE.as_posix()
    assert f.size == SIZE and f.sha256 == SHA
    assert f.url() == f"https://huggingface.co/{f.repo}/resolve/{f.revision}/{f.name}"
    assert "/resolve/main/" not in f.url()
    # the neighbours: the set is where the fetcher, the download service and the engine look for it
    assert SET.DOWNLOAD_NAME == KEY and mds._OTHER_DOWNLOADS[KEY] is SET
    assert mmf.for_package("whisper_large_v3_turbo") is SET is mmf.SETS["whisper_large_v3_turbo"]
    assert mmf.AUDIOCPP_PACKAGE_SETS["whisper_large_v3_turbo"] is SET
    assert ac.package_source_url("whisper_large_v3_turbo", "q8_0") == (
        f"https://huggingface.co/{f.repo}/blob/{f.revision}/{f.name}")


def test_its_name_is_one_the_front_end_picks_up_and_the_dialog_says_what_it_is():
    import re
    assert re.fullmatch(r"^audiocpp-[a-z0-9][a-z0-9.-]*-models$", KEY)
    assert SET.display_name_of() == "Whisper large-v3-turbo for audio.cpp"
    assert SET.display_name_of({"precision": "f16"}) == "Whisper large-v3-turbo for audio.cpp"   # one precision only
    assert "voice messages" in SET.purpose_of().lower() and "1.37 GiB" in SET.purpose_of()
    assert "measured at 1364 MiB" in SET.purpose_of()                  # the dialog says what the figure is, not a guess
    assert "transformers" not in SET.CONSEQUENCE_IF_DECLINED + SET.purpose_of()


def test_its_licence_is_mit_and_the_page_is_the_licence_at_the_pinned_revision():
    assert SET.LICENCE["key"] == "mit" == ac.package_licence("whisper_large_v3_turbo") == ac.WHISPER_LICENCE
    assert SET.LICENCE["url"] == (
        "https://huggingface.co/amx-community/whisper-large-v3-turbo-GGUF/blob/"
        "f9fa6fb36f38952b8d7fcce6e2272ae7429c78ea/LICENSE")
    assert ac.package_licence_url("whisper_large_v3_turbo") == SET.LICENCE["url"]


def test_it_has_one_precision_and_so_no_setting():
    assert not hasattr(ac.AudioCppConfig, "whisper_precision")
    settings = SimpleNamespace(get=lambda s, k, f=None: "f16" if k.endswith("_precision") else f, dpc_home_dir="x")
    assert SET.download_config(settings)["precision"] == "q8_0"   # whatever any other `_precision` says


def test_the_row_the_registration_and_the_problem(tmp_path):
    home, engine = _engine(tmp_path)
    row = _row(engine)
    assert row["name"] == "Whisper large-v3-turbo" and row["setting"] is None and row["precision"] == "q8_0"
    assert row["download_name"] == KEY and row["present"] is False and row["licence"]["key"] == "mit"
    assert row["precisions"][0]["size_bytes"] == SIZE and row["precisions"][0]["vram_mib"] == 1400
    reg = engine.whisper_registration()
    assert (reg.id, reg.family, reg.task) == ("whisper_large_v3_turbo", "crisperwhisper", "asr")
    assert reg.path == ac.default_models_dir(home) / FILE
    assert "no Whisper large-v3-turbo package (Q8_0)" in engine.whisper_problem()
    _put(home, SIZE)
    assert engine.whisper_problem() is None and _row(engine)["present"] is True
    # the neighbouring sizes are not a complete package: shown as missing, never offered as present
    for size in (SIZE - 1, SIZE + 1):
        _put(home, size)
        assert _row(engine)["present"] is False


def test_the_music_server_never_registers_it_and_the_fetcher_lists_what_is_missing(tmp_path):
    home, engine = _engine(tmp_path)
    _put(home, SIZE)
    assert "whisper_large_v3_turbo" not in {m.id for m in engine._models_for_start()}
    assert SET.missing_files({"models_dir": str(ac.default_models_dir(home)), "precision": "q8_0"}) == []
    _put(home, SIZE - 1)
    assert SET.missing_files({"models_dir": str(ac.default_models_dir(home)), "precision": "q8_0"}) == [
        {"name": "whisper-large-v3-turbo-q8_0.gguf", "size_bytes": SIZE}]


def test_the_install_line_names_the_download_and_the_dialog_is_offered_for_it(tmp_path):
    home, engine = _engine(tmp_path)
    info = engine.package_install_info("whisper_large_v3_turbo")
    assert info == {"binary_present": True, "model_files_present": False, "download_name": KEY}
    _put(home, SIZE)
    assert engine.package_install_info("whisper_large_v3_turbo")["model_files_present"] is True
    assert KEY in set(mds._OTHER_DOWNLOADS)


@pytest.mark.parametrize("name", ["whisper-large-v3-turbo", "whisper_large_v3_turbo", "audiocpp-whisper-models"])
def test_a_word_that_is_not_the_download_name_is_not_a_download(name):
    # neighbours of the key: another spelling is no module (the front end shows only `audiocpp-<package>-models`)
    assert name not in mds._OTHER_DOWNLOADS

