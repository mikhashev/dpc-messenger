"""Two words that differ on purpose: `ace_step` is audio.cpp's family and DPC's key for its ACE-Step 1.5 package
(`AUDIOCPP_PACKAGE_SETS`), `acestep` is DPC's engine key for acestep.cpp (`SETS`). `install_music_model_files` looks
a word up in `AUDIOCPP_PACKAGE_SETS` first, so a package set filed under `acestep` would take acestep.cpp's download
for its own. And a package that has several precisions downloads the one ITS setting chooses, never another family's
(`AudioCppPackageSet.download_config` once fell through to YuE2's).

No internet and nothing under `~/.dpc`."""

from types import SimpleNamespace

import pytest

from dpc_client_core.managers import music_model_fetcher as mmf
from dpc_client_core.model_download_service import ModelDownloadService
from dpc_client_core.music import audiocpp as ac
from dpc_client_core.service import CoreService
from dpc_client_core.settings import Settings
from tests.test_a_music_engines_model_files_are_downloaded_after_consent_resume_a_cut_and_show_their_licence import (  # noqa: E501
    FakeApi,
)
from tests.test_the_audio_cpp_server_is_started_by_dpc_and_unloads_its_model_when_it_lets_go_of_the_card import (
    install_binary, make_engine,
)


class _AcestepCpp:
    """acestep.cpp as `install_music_model_files` reads it: a key, a name and an installed program."""
    KEY = "acestep"
    DISPLAY = "acestep.cpp"

    def install_info(self):
        return {"binary_present": True}


@pytest.fixture
def host(tmp_path):
    home = tmp_path / "home"
    settings = Settings(home)
    api = FakeApi()
    service = ModelDownloadService(llm_manager=None, settings=settings, local_api=api)
    install_binary(home)
    audio, cpp = make_engine(home), _AcestepCpp()
    asked = []

    def pick(engine_key=None):
        asked.append(engine_key)
        return {"audiocpp": audio, "acestep": cpp}[engine_key]
    return SimpleNamespace(settings=settings, model_download_service=service, api=api, _music_engine=pick,
                           home=home, engine=audio, asked=asked)


def test_the_two_words_are_two_sets_and_no_package_set_is_filed_under_acestep():
    assert "acestep" not in mmf.AUDIOCPP_PACKAGE_SETS and mmf.AUDIOCPP_PACKAGE_SETS["ace_step"] is mmf.AUDIOCPP_ACE_STEP_MODELS
    assert mmf.SETS["acestep"] is mmf.ACESTEP_MODELS and mmf.SETS["ace_step"] is mmf.AUDIOCPP_ACE_STEP_MODELS
    assert mmf.ACESTEP_MODELS.DOWNLOAD_NAME == "acestep-models"
    assert mmf.AUDIOCPP_ACE_STEP_MODELS.DOWNLOAD_NAME == "audiocpp-ace-step-models"
    # The package set's engine word is the key it is downloaded by, and audio.cpp's family word.
    assert (mmf.AUDIOCPP_ACE_STEP_MODELS.ENGINE, mmf.AUDIOCPP_ACE_STEP_MODELS.FAMILY) == ("ace_step", ac.ACE_STEP_FAMILY)
    # Every package key is its set's own engine word, so none can be a neighbour's.
    for key, models in mmf.AUDIOCPP_PACKAGE_SETS.items():
        assert models.ENGINE == key


@pytest.mark.asyncio
async def test_downloading_acestep_still_reaches_acestep_cpps_set_and_ace_step_reaches_audio_cpps(host):
    out = await CoreService.install_music_model_files(host, "acestep")
    assert out["download_name"] == "acestep-models" and host.asked == ["acestep"]
    [required] = host.api.named("model_download_required")
    assert required["model_name"] == "acestep-models"
    # The neighbour: the audio.cpp package word reaches the audio.cpp engine and its own set.
    out = await CoreService.install_music_model_files(host, "ace_step")
    assert out["download_name"] == "audiocpp-ace-step-models" and host.asked == ["acestep", "audiocpp"]


@pytest.mark.asyncio
@pytest.mark.parametrize("written,label", [("", "BF16"), ("q8_0", "Q8_0")])
async def test_the_ace_step_download_uses_the_ace_step_precision_not_another_familys(host, written, label):
    # Other families choose differently, so a fall-through to any of them would show.
    host.settings.set_music_settings(audiocpp_yue2_precision="bf16", audiocpp_ace_music_precision="q4_0")
    if written:
        host.settings.set_music_settings(audiocpp_ace_step_precision=written)
    models = mmf.AUDIOCPP_ACE_STEP_MODELS
    assert models.download_config(host.settings)["precision"] == (written or "bf16")
    out = await CoreService.install_music_model_files(host, "ace_step")
    assert out["asked"] is True
    [payload] = host.api.named("model_download_required")
    assert payload["display_name"] == f"{models.NAME} ({label}) for audio.cpp"
    assert payload["size_bytes"] == models.PRECISIONS[written or "bf16"].size


def test_a_package_with_several_precisions_and_no_setting_of_its_own_gets_its_default_not_yue2s(tmp_path):
    settings = Settings(tmp_path / "home")
    settings.set_music_settings(audiocpp_yue2_precision="bf16")
    stand_in = mmf.AudioCppPackageSet(
        engine="x", family="not_a_family_with_a_setting", setting="", default_precision="q8_0",
        precisions={"q8_0": mmf.AUDIOCPP_ACE_STEP_MODELS.PRECISIONS["q8_0"], "bf16": mmf.AUDIOCPP_ACE_STEP_MODELS.PRECISIONS["bf16"]},
        download_name="audiocpp-x-models", purpose="x", consequence="x",
        licence={"key": "mit", "url": "https://example.invalid/", "note": "x"})
    assert stand_in.download_config(settings)["precision"] == "q8_0"
    # The neighbour: YuE2's own packages do follow its setting.
    assert mmf.AUDIOCPP_YUE2_RS_FTW_V2_MODELS.download_config(settings)["precision"] == "bf16"


def test_the_ace_step_package_is_listed_with_its_own_setting_so_the_form_binds_its_own_key(tmp_path):
    engine = make_engine(tmp_path)
    [row] = [p for p in engine.packages() if p["family"] == "ace_step"]
    assert row["setting"] == "audiocpp_ace_step_precision" and row["install_key"] == "ace_step"
    [music] = [p for p in engine.packages() if p["family"] == "ace_music"]
    assert music["setting"] == "audiocpp_ace_music_precision"        # not shared
