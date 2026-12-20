"""SheetSage2 (audio to a score) as an audio.cpp package: pinned, offered for download through the consent dialog as
`audiocpp-sheetsage2-models` ("SheetSage2 for audio.cpp"), listed in the engine settings' packages table, and
registered on the server with its encoder attention tiled. No job runs on it yet (Mike's call, team chat 791,
2026-12-19). It has one precision, `orig`, so no `[music]` key chooses it.

Nothing is downloaded: the pin is read, and a package file is a sparse file of the pinned size.
"""

from types import SimpleNamespace

import pytest

from dpc_client_core import model_download_service as mds
from dpc_client_core.managers import music_model_fetcher as mmf
from dpc_client_core.model_download_service import ModelDownloadService
from dpc_client_core.music import audiocpp as ac
from dpc_client_core.settings import Settings
from tests.test_the_audio_cpp_server_is_started_by_dpc_and_unloads_its_model_when_it_lets_go_of_the_card import (
    install_binary, make_engine,
)

KEY = "audiocpp-sheetsage2-models"
SIZE = 2708224256
FILE = "SheetSage2-GGUF/sheetsage2-orig.gguf"


class FakeApi:
    def __init__(self):
        self.events = []

    async def broadcast_event(self, name, payload):
        self.events.append((name, payload))

    def named(self, name):
        return [p for n, p in self.events if n == name]


def _engine(tmp_path, binary=True):
    home = tmp_path / "dpc"
    if binary:
        install_binary(home)
    return home, make_engine(home)


def _put(home, size=SIZE):
    path = ac.default_models_dir(home) / FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as out:
        out.truncate(size)      # sparse: the size is what presence reads
    return path


def _row(engine):
    return next(p for p in engine.packages() if p["family"] == "sheetsage2")


class TestThePin:
    def test_it_is_pinned_by_repo_commit_name_size_and_sha256_at_the_commit_not_main(self):
        [(precision, f)] = mmf.AUDIOCPP_SHEETSAGE2_MODELS.PRECISIONS.items()
        assert precision == "orig" and f.role == "orig"
        assert f.repo == "audio-cpp/SheetSage2-GGUF"
        assert f.revision == "4e88814450385334524e50df43724af583f74206"
        assert f.name == "sheetsage2-orig.gguf" and f.target == FILE
        assert f.size == SIZE
        assert f.sha256 == "d858bfdf5ac7be16261ac6ee38754d6fca502149131b44a5262b4039fb72876e"
        assert f.url() == f"https://huggingface.co/{f.repo}/resolve/{f.revision}/{f.name}"
        assert f.target == ac.SHEETSAGE2_PACKAGE.as_posix()

    def test_the_set_is_found_by_family_and_by_the_word_the_install_takes(self):
        models = mmf.AUDIOCPP_SHEETSAGE2_MODELS
        assert mmf.for_package("sheetsage2") is models
        assert mmf.AUDIOCPP_PACKAGE_SETS["sheetsage2"] is models and mmf.for_engine("sheetsage2") is models
        assert mmf.for_package("ace_music") is not models       # the neighbours still resolve to themselves
        assert models.NAME == ac.package_name("sheetsage2") == "SheetSage2"
        assert ac.precisions_of("sheetsage2") is ac.SHEETSAGE2_PRECISIONS

    def test_it_has_no_precision_setting_and_the_other_packages_keep_theirs(self):
        assert not hasattr(ac, "SHEETSAGE2_PRECISION_SETTING")
        assert not hasattr(ac.AudioCppConfig, "sheetsage2_precision")
        # download_config names `orig` whatever `yue2_precision` says
        settings = SimpleNamespace(get=lambda s, k, f=None: "bf16" if k == "audiocpp_yue2_precision" else f,
                                   dpc_home_dir="x")
        assert mmf.AUDIOCPP_SHEETSAGE2_MODELS.download_config(settings)["precision"] == "orig"
        assert mmf.AUDIOCPP_YUE2_STOCK_MODELS.download_config(settings)["precision"] == "bf16"

    def test_the_licence_is_cc_by_nc_4_0(self):
        assert mmf.AUDIOCPP_SHEETSAGE2_MODELS.LICENCE["key"] == "cc-by-nc-4.0"
        assert ac.package_licence("sheetsage2") == "cc-by-nc-4.0"
        assert mmf.AUDIOCPP_SHEETSAGE2_MODELS.LICENCE["url"].endswith("4e88814450385334524e50df43724af583f74206/README.md")


class TestThePackagesTable:
    def test_the_row_names_the_package_with_one_precision_and_no_setting(self, tmp_path):
        _, engine = _engine(tmp_path)
        row = _row(engine)
        assert row["name"] == "SheetSage2" and row["backbone"] is None
        assert row["setting"] is None and row["precision"] == "orig" and row["offered"] is True
        assert row["download_name"] == KEY and row["install_key"] == "sheetsage2"
        assert row["licence"]["key"] == "cc-by-nc-4.0"
        [p] = row["precisions"]
        assert (p["precision"], p["label"], p["size_bytes"], p["vram_mib"]) == ("orig", "ORIG", SIZE, 4306)
        assert "5:17" in p["vram_note"] and "attention_tile_rows 1024" in p["vram_note"]

    def test_the_others_keep_their_rows_and_their_settings(self, tmp_path):
        _, engine = _engine(tmp_path)
        rows = {(r["family"], r["backbone"]): r["setting"] for r in engine.packages()}
        assert rows[("mel_band_roformer", None)] == "audiocpp_mel_band_roformer_precision"
        assert rows[("ace_music", None)] == "audiocpp_ace_music_precision"
        assert rows[("yue2", "stock")] == "audiocpp_yue2_precision"
        assert [r["family"] for r in engine.packages() if r["setting"] is None] == ["sheetsage2", "gigaam_vad", "rosvot",
                                                                                         "whisper_large_v3_turbo"]

    def test_without_the_file_it_is_missing_and_with_it_present(self, tmp_path):
        home, engine = _engine(tmp_path)
        row = _row(engine)
        assert row["present"] is False and row["file_count"] == 1
        assert row["missing_files"] == [{"name": "sheetsage2-orig.gguf", "size_bytes": SIZE}]
        _put(home)
        row = _row(engine)
        assert row["present"] is True and row["missing_files"] == [] and row["precisions"][0]["present"] is True
        assert engine.package_install_info("sheetsage2")["model_files_present"] is True
        assert engine.package_install_info("sheetsage2")["download_name"] == KEY

    @pytest.mark.parametrize("size", [SIZE - 3, SIZE + 1, 0])
    def test_a_file_of_another_size_is_not_present_as_package_complete_says(self, tmp_path, size):
        home, engine = _engine(tmp_path)
        _put(home, size)
        row = _row(engine)
        assert row["present"] is False
        assert [f["name"] for f in row["missing_files"]] == ["sheetsage2-orig.gguf"]
        assert engine.package_present(ac.SHEETSAGE2_PRECISIONS["orig"])       # still there, so routing sees it
        assert not engine.package_complete(ac.SHEETSAGE2_PRECISIONS["orig"])
        assert engine.package_install_info("sheetsage2")["model_files_present"] is False


class TestTheRegistration:
    def test_it_registers_the_file_under_its_family_with_the_attention_tiled(self, tmp_path):
        home, engine = _engine(tmp_path)
        reg = engine.sheetsage2_registration()
        assert (reg.id, reg.family, reg.task, reg.mode) == ("sheetsage2", "sheetsage2", "midi", "offline")
        assert reg.path == ac.default_models_dir(home) / FILE
        assert dict(reg.session_options) == {"sheetsage2.attention_tile_rows": "1024"}
        assert reg.as_config()["session_options"] == {"sheetsage2.attention_tile_rows": "1024"}
        assert reg.as_config()["lazy"] is True

    def test_a_start_registers_it_when_the_file_is_here_and_not_when_it_is_not(self, tmp_path):
        home, engine = _engine(tmp_path)
        ac_other = ac.default_models_dir(home) / ac.ACE_MUSIC_PRECISIONS["q8_0"].package
        ac_other.parent.mkdir(parents=True, exist_ok=True)
        ac_other.write_bytes(b"GGUF")
        assert "sheetsage2" not in {m.id for m in engine._models_for_start()}
        _put(home)
        ids = {m.id: m for m in engine._models_for_start()}
        assert {"ace_music", "sheetsage2"} <= set(ids)
        assert dict(ids["sheetsage2"].session_options) == {"sheetsage2.attention_tile_rows": "1024"}


class TestTheProblem:
    def test_none_when_the_file_is_here(self, tmp_path):
        home, engine = _engine(tmp_path)
        _put(home)
        assert engine.sheetsage2_problem() is None

    def test_it_names_the_missing_package_without_a_path_otherwise(self, tmp_path):
        home, engine = _engine(tmp_path)
        problem = engine.sheetsage2_problem()
        assert "no SheetSage2 package (ORIG)" in problem and "Download button" in problem
        assert str(home) not in problem

    def test_a_missing_server_is_said_before_the_package(self, tmp_path):
        home, engine = _engine(tmp_path, binary=False)
        _put(home)
        assert "audio.cpp is not installed" in engine.sheetsage2_problem()


@pytest.fixture
def host(tmp_path):
    settings = Settings(tmp_path / "home")
    api = FakeApi()
    return SimpleNamespace(settings=settings, api=api,
                           service=ModelDownloadService(llm_manager=None, settings=settings, local_api=api))


class TestTheDownloadService:
    def test_the_download_is_offered_under_its_name_and_the_name_shown_has_no_precision(self):
        assert mds._OTHER_DOWNLOADS[KEY] is mmf.AUDIOCPP_SHEETSAGE2_MODELS
        assert mmf.AUDIOCPP_SHEETSAGE2_MODELS.display_name_of() == "SheetSage2 for audio.cpp"
        # another precision named by a config changes nothing: there is one
        assert mmf.AUDIOCPP_SHEETSAGE2_MODELS.display_name_of({"precision": "q8_0"}) == "SheetSage2 for audio.cpp"
        # the neighbours still name theirs
        assert mmf.AUDIOCPP_ACE_MUSIC_MODELS.display_name_of({"precision": "f16"}) == "ACE Music V1 Flash (F16) for audio.cpp"

    def test_the_purpose_offers_no_other_precision_when_there_is_only_one(self):
        purpose = mmf.AUDIOCPP_SHEETSAGE2_MODELS.purpose_of()
        assert "peak VRAM" in purpose and "another precision" not in purpose
        # the neighbour with several precisions still points at the engine settings
        assert "another precision in the engine settings" in mmf.AUDIOCPP_ACE_MUSIC_MODELS.purpose_of(
            {"precision": "f16"})

    @pytest.mark.asyncio
    async def test_the_offer_carries_name_licence_size_and_source(self, host):
        await host.service.maybe_emit_required(KEY, purpose="p", consequence_if_declined="c")
        [payload] = host.api.named("model_download_required")
        assert payload["model_name"] == KEY
        assert payload["display_name"] == "SheetSage2 for audio.cpp"
        assert payload["licence"]["key"] == "cc-by-nc-4.0"
        assert payload["source"] == "audio-cpp/SheetSage2-GGUF"
        assert payload["file_count"] == 1
        assert payload["missing_files"] == [{"name": "sheetsage2-orig.gguf", "size_bytes": SIZE}]

    @pytest.mark.asyncio
    async def test_a_yue2_precision_in_music_settings_does_not_change_the_offer(self, host):
        host.settings.set("music", "audiocpp_yue2_precision", "bf16")
        await host.service.maybe_emit_required(KEY, purpose="p", consequence_if_declined="c")
        [payload] = host.api.named("model_download_required")
        assert payload["display_name"] == "SheetSage2 for audio.cpp"
        assert payload["missing_files"][0]["name"] == "sheetsage2-orig.gguf"
