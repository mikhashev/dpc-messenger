"""Qwen3-ASR 1.7B, GigaAM v4 (speech recognition) and GigaAM VAD (finding the speech) as audio.cpp packages: pinned, offered for download through the
consent dialog as `audiocpp-qwen3-asr-models` ("Qwen3-ASR 1.7B (Q8_0) for audio.cpp") and `audiocpp-gigaam-asr-models`
("GigaAM v4 (F16) for audio.cpp"), listed in the engine settings' packages table and registered on the server. No job
runs on them and Transcribe stays on Whisper (Mike's call, team chat 840 and 842, 2026-12-19). Each has two precisions,
so `[music] audiocpp_qwen3_asr_precision` (default q8_0) and `audiocpp_gigaam_asr_precision` (default f16) choose them;
GigaAM VAD has one (f32) and no setting.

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

QWEN = "qwen3_asr"
GIGA = "gigaam_asr"
QWEN_KEY = "audiocpp-qwen3-asr-models"
GIGA_KEY = "audiocpp-gigaam-asr-models"
QWEN_SIZES = {"q8_0": 2473017600, "f16": 4087660800}
GIGA_SIZES = {"q8_0": 270912032, "f16": 489270432}
QWEN_FILE = {"q8_0": "Qwen3-ASR-1.7B-GGUF/qwen3-asr-1.7b-q8_0.gguf", "f16": "Qwen3-ASR-1.7B-GGUF/qwen3-asr-1.7b-f16.gguf"}
GIGA_FILE = {"q8_0": "GigaAM-ASR-GGUF/gigaam-v4-rnnt-q8_0.gguf", "f16": "GigaAM-ASR-GGUF/gigaam-v4-rnnt-f16.gguf"}
CASES = [(QWEN, QWEN_SIZES, QWEN_FILE, "q8_0"), (GIGA, GIGA_SIZES, GIGA_FILE, "f16")]


class FakeApi:
    def __init__(self):
        self.events = []

    async def broadcast_event(self, name, payload):
        self.events.append((name, payload))

    def named(self, name):
        return [p for n, p in self.events if n == name]


def _engine(tmp_path, binary=True, settings=None):
    home = tmp_path / "dpc"
    if binary:
        install_binary(home)
    return home, make_engine(home, settings)


def _put(home, rel, size):
    path = ac.default_models_dir(home) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as out:
        out.truncate(size)      # sparse: the size is what presence reads
    return path


def pinned_name(family, precision):
    """The name a pin carries: audio.cpp's own repository names the file with its folder, the community one without."""
    return mmf.for_package(family).PRECISIONS[precision].name


def _row(engine, family):
    return next(p for p in engine.packages() if p["family"] == family)


class TestThePins:
    def test_qwen3_asr_is_pinned_per_precision_at_the_commit_not_main(self):
        pins = mmf.AUDIOCPP_QWEN3_ASR_MODELS.PRECISIONS
        assert set(pins) == {"q8_0", "f16"}
        shas = {"q8_0": "3bc2462eca3a3a8f56abcd860d0943ffdc0546547dde55a9d08589607d6f3936",
                "f16": "59baf62f2454a1b4d1d9ffed730dbf1d0bce28ed6fec30897de17f9d6d452fc3"}
        for precision, f in pins.items():
            assert f.repo == "audio-cpp/audio.cpp-gguf"
            assert f.revision == "6cfb9fb92f11caa4c99665eff95f9ed44daad818"
            assert f.name == f.target == QWEN_FILE[precision] and f.role == precision
            assert f.size == QWEN_SIZES[precision] and f.sha256 == shas[precision]
            assert f.url() == f"https://huggingface.co/{f.repo}/resolve/{f.revision}/{f.name}"

    def test_gigaam_v4_is_pinned_from_the_community_repository_in_the_docs_folder(self):
        pins = mmf.AUDIOCPP_GIGAAM_ASR_MODELS.PRECISIONS
        assert set(pins) == {"q8_0", "f16"}
        shas = {"q8_0": "14ad051b9e61a732aca2b7de8466553a64a6d6749341f2440cc5afa59c4ebe53",
                "f16": "e1f68a83d47b28f9964c88706eaff9a5d8fd0725334acaae0b62b19285925a2c"}
        for precision, f in pins.items():
            assert f.repo == "amx-community/GigaAM-v4-GGUF"
            assert f.revision == "02bb829817f9ae563a8ca8c6b91bb42f62e11524"
            assert f.name == f"gigaam-v4-rnnt-{precision}.gguf" and f.target == GIGA_FILE[precision]
            assert f.size == GIGA_SIZES[precision] and f.sha256 == shas[precision]
            assert f.url() == f"https://huggingface.co/{f.repo}/resolve/{f.revision}/{f.name}"
        # the voice-activity model of the same repository is not part of the package
        assert not any("vad" in f.name for f in mmf.AUDIOCPP_GIGAAM_ASR_MODELS.FILES)

    @pytest.mark.parametrize("family,key,models", [(QWEN, QWEN_KEY, "AUDIOCPP_QWEN3_ASR_MODELS"),
                                                   (GIGA, GIGA_KEY, "AUDIOCPP_GIGAAM_ASR_MODELS")])
    def test_the_set_is_found_by_family_by_engine_word_and_by_download_name(self, family, key, models):
        want = getattr(mmf, models)
        assert mmf.for_package(family) is want and mmf.for_engine(family) is want
        assert mmf.AUDIOCPP_PACKAGE_SETS[family] is want and mds._OTHER_DOWNLOADS[key] is want
        assert want.DOWNLOAD_NAME == key
        assert mmf.for_package("ace_music") is not want        # the neighbours still resolve to themselves
        assert ac.precisions_of(family) is getattr(ac, f"{family.upper()}_PRECISIONS")

    def test_names_and_licences_come_from_the_model_cards(self):
        assert mmf.AUDIOCPP_QWEN3_ASR_MODELS.NAME == ac.package_name(QWEN) == "Qwen3-ASR 1.7B"
        assert mmf.AUDIOCPP_GIGAAM_ASR_MODELS.NAME == ac.package_name(GIGA) == "GigaAM v4"
        assert ac.package_licence(QWEN) == "apache-2.0" and ac.package_licence(GIGA) == "mit"
        assert "/Qwen/Qwen3-ASR-1.7B/blob/" in ac.package_licence_url(QWEN)
        assert ac.package_licence_url(GIGA).endswith(
            "amx-community/GigaAM-v4-GGUF/blob/02bb829817f9ae563a8ca8c6b91bb42f62e11524/README.md")


class TestThePrecisionSetting:
    def _read(self, **values):
        return ac.read_config(lambda s, k, f=None: values.get(k, f), "x")

    def test_qwen3_asr_defaults_to_q8_0_and_f16_can_be_chosen(self):
        assert self._read().qwen3_asr_precision == "q8_0"
        assert self._read(audiocpp_qwen3_asr_precision="f16").qwen3_asr_precision == "f16"
        assert self._read(audiocpp_qwen3_asr_precision=" F16 ").qwen3_asr_precision == "f16"      # case, spaces

    def test_gigaam_defaults_to_f16_and_q8_0_can_be_chosen(self):
        assert self._read().gigaam_asr_precision == "f16"
        assert self._read(audiocpp_gigaam_asr_precision="q8_0").gigaam_asr_precision == "q8_0"

    def test_a_word_the_package_lacks_falls_back_to_its_default(self):
        assert self._read(audiocpp_qwen3_asr_precision="q4_0").qwen3_asr_precision == "q8_0"
        assert self._read(audiocpp_gigaam_asr_precision="bf16").gigaam_asr_precision == "f16"
        assert self._read(audiocpp_qwen3_asr_precision="").qwen3_asr_precision == "q8_0"

    def test_the_download_follows_the_setting_of_its_own_package_only(self):
        settings = SimpleNamespace(get=lambda s, k, f=None: {"audiocpp_qwen3_asr_precision": "f16",
                                                              "audiocpp_yue2_precision": "bf16"}.get(k, f),
                                   dpc_home_dir="x")
        assert mmf.AUDIOCPP_QWEN3_ASR_MODELS.download_config(settings)["precision"] == "f16"
        assert mmf.AUDIOCPP_GIGAAM_ASR_MODELS.download_config(settings)["precision"] == "f16"   # its own default
        assert mmf.AUDIOCPP_ACE_MUSIC_MODELS.download_config(settings)["precision"] == "q8_0"
        assert mmf.AUDIOCPP_YUE2_STOCK_MODELS.download_config(settings)["precision"] == "bf16"

    def test_the_music_form_reads_and_writes_the_two_keys(self, tmp_path):
        settings = Settings(tmp_path / "home")
        form = settings.get_music_settings() if hasattr(settings, "get_music_settings") else None
        if form is not None:
            assert form["audiocpp_qwen3_asr_precision"] == "q8_0" and form["audiocpp_gigaam_asr_precision"] == "f16"
        settings.set_music_settings(audiocpp_qwen3_asr_precision="F16", audiocpp_gigaam_asr_precision="q8_0")
        assert settings.get("music", "audiocpp_qwen3_asr_precision") == "f16"
        assert settings.get("music", "audiocpp_gigaam_asr_precision") == "q8_0"
        with pytest.raises(ValueError, match="audiocpp_qwen3_asr_precision"):
            settings.set_music_settings(audiocpp_qwen3_asr_precision="q4_0")


class TestThePackagesTable:
    @pytest.mark.parametrize("family,sizes,files,default", CASES)
    def test_the_row_names_the_package_its_setting_and_both_precisions(self, tmp_path, family, sizes, files, default):
        _, engine = _engine(tmp_path)
        row = _row(engine, family)
        assert row["backbone"] is None and row["setting"] == f"audiocpp_{family}_precision"
        assert row["precision"] == default and row["offered"] is True
        assert row["download_name"] == (QWEN_KEY if family == QWEN else GIGA_KEY) and row["install_key"] == family
        assert {p["precision"]: p["size_bytes"] for p in row["precisions"]} == sizes
        assert all(p["vram_mib"] is None and p["vram_note"] == "unmeasured" for p in row["precisions"])

    def test_the_chosen_precision_moves_the_row_and_the_neighbours_keep_theirs(self, tmp_path):
        _, engine = _engine(tmp_path, settings={"audiocpp_qwen3_asr_precision": "f16",
                                                "audiocpp_gigaam_asr_precision": "q8_0"})
        assert _row(engine, QWEN)["precision"] == "f16" and _row(engine, GIGA)["precision"] == "q8_0"
        rows = {(r["family"], r["backbone"]): r["setting"] for r in engine.packages()}
        assert rows[("ace_music", None)] == "audiocpp_ace_music_precision"
        assert rows[("yue2", "stock")] == "audiocpp_yue2_precision"
        assert rows[("sheetsage2", None)] is None                     # the one-precision row keeps no setting

    @pytest.mark.parametrize("family,sizes,files,default", CASES)
    def test_without_the_file_it_is_missing_and_with_it_present(self, tmp_path, family, sizes, files, default):
        home, engine = _engine(tmp_path)
        row = _row(engine, family)
        assert row["present"] is False and row["file_count"] == 1
        assert row["missing_files"] == [{"name": pinned_name(family, default), "size_bytes": sizes[default]}]
        _put(home, files[default], sizes[default])
        row = _row(engine, family)
        assert row["present"] is True and row["missing_files"] == []
        assert engine.package_install_info(family)["model_files_present"] is True

    @pytest.mark.parametrize("family,sizes,files,default", CASES)
    def test_the_other_precisions_file_does_not_stand_in_for_the_chosen_one(self, tmp_path, family, sizes, files, default):
        home, engine = _engine(tmp_path)
        other = "f16" if default == "q8_0" else "q8_0"
        _put(home, files[other], sizes[other])
        assert _row(engine, family)["present"] is False
        assert engine.package_install_info(family)["model_files_present"] is False

    @pytest.mark.parametrize("size", [-3, 1, 0])
    def test_a_file_of_another_size_is_not_complete(self, tmp_path, size):
        home, engine = _engine(tmp_path)
        _put(home, QWEN_FILE["q8_0"], QWEN_SIZES["q8_0"] + size if size else 0)
        assert _row(engine, QWEN)["present"] is False
        assert not engine.package_complete(ac.QWEN3_ASR_PRECISIONS["q8_0"])


class TestTheRegistration:
    def test_each_registers_its_file_under_its_family_with_the_asr_task(self, tmp_path):
        home, engine = _engine(tmp_path)
        q = engine.qwen3_asr_registration()
        assert (q.id, q.family, q.task, q.mode) == ("qwen3_asr", "qwen3_asr", "asr", "offline")
        assert q.path == ac.default_models_dir(home) / QWEN_FILE["q8_0"]
        g = engine.gigaam_asr_registration()
        assert (g.id, g.family, g.task) == ("gigaam_asr", "gigaam_asr", "asr")
        assert g.path == ac.default_models_dir(home) / GIGA_FILE["f16"]
        assert dict(g.session_options) == {}                       # the punctuated head is the default

    def test_the_chosen_precision_picks_the_file(self, tmp_path):
        home, engine = _engine(tmp_path, settings={"audiocpp_qwen3_asr_precision": "f16",
                                                   "audiocpp_gigaam_asr_precision": "q8_0"})
        assert engine.qwen3_asr_registration().path == ac.default_models_dir(home) / QWEN_FILE["f16"]
        assert engine.gigaam_asr_registration().path == ac.default_models_dir(home) / GIGA_FILE["q8_0"]

    def test_a_start_registers_what_is_here_and_not_what_is_not(self, tmp_path):
        home, engine = _engine(tmp_path)
        assert not {"qwen3_asr", "gigaam_asr"} & {m.id for m in engine._models_for_start()}
        _put(home, QWEN_FILE["q8_0"], 5)
        _put(home, GIGA_FILE["q8_0"], 5)       # the chosen GigaAM precision is f16: not this file
        ids = {m.id for m in engine._models_for_start()}
        assert "qwen3_asr" in ids and "gigaam_asr" not in ids
        _put(home, GIGA_FILE["f16"], 5)
        assert "gigaam_asr" in {m.id for m in engine._models_for_start()}


class TestTheProblem:
    @pytest.mark.parametrize("family,name,label,asks", [(QWEN, "Qwen3-ASR 1.7B", "Q8_0", "qwen3_asr_problem"),
                                                        (GIGA, "GigaAM v4", "F16", "gigaam_asr_problem")])
    def test_none_when_here_a_named_package_otherwise_and_the_server_first(self, tmp_path, family, name, label, asks):
        home, engine = _engine(tmp_path)
        problem = getattr(engine, asks)()
        assert f"no {name} package ({label})" in problem and "Download button" in problem
        assert str(home) not in problem
        files, sizes = (QWEN_FILE, QWEN_SIZES) if family == QWEN else (GIGA_FILE, GIGA_SIZES)
        default = "q8_0" if family == QWEN else "f16"
        _put(home, files[default], sizes[default])
        assert getattr(engine, asks)() is None
        home2, bare = _engine(tmp_path / "b", binary=False)
        _put(home2, files[default], sizes[default])
        assert "audio.cpp is not installed" in getattr(bare, asks)()


@pytest.fixture
def host(tmp_path):
    settings = Settings(tmp_path / "home")
    api = FakeApi()
    return SimpleNamespace(settings=settings, api=api,
                           service=ModelDownloadService(llm_manager=None, settings=settings, local_api=api))


class TestTheDownloadService:
    def test_the_name_shown_carries_the_chosen_precision(self):
        assert mmf.AUDIOCPP_QWEN3_ASR_MODELS.display_name_of() == "Qwen3-ASR 1.7B (Q8_0) for audio.cpp"
        assert mmf.AUDIOCPP_QWEN3_ASR_MODELS.display_name_of({"precision": "f16"}) == "Qwen3-ASR 1.7B (F16) for audio.cpp"
        assert mmf.AUDIOCPP_GIGAAM_ASR_MODELS.display_name_of() == "GigaAM v4 (F16) for audio.cpp"
        assert mmf.AUDIOCPP_GIGAAM_ASR_MODELS.display_name_of({"precision": "q8_0"}) == "GigaAM v4 (Q8_0) for audio.cpp"
        assert mmf.AUDIOCPP_GIGAAM_ASR_MODELS.display_name_of({"precision": "bf16"}) == "GigaAM v4 (F16) for audio.cpp"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("key,display,licence,source,name,size,purpose", [
        (QWEN_KEY, "Qwen3-ASR 1.7B (Q8_0) for audio.cpp", "apache-2.0", "audio-cpp/audio.cpp-gguf",
         "Qwen3-ASR-1.7B-GGUF/qwen3-asr-1.7b-q8_0.gguf", 2473017600, "Recognising speech and sung words with Qwen3-ASR 1.7B on audio.cpp"),
        (GIGA_KEY, "GigaAM v4 (F16) for audio.cpp", "mit", "amx-community/GigaAM-v4-GGUF",
         "gigaam-v4-rnnt-f16.gguf", 489270432, "Recognising speech and sung words with GigaAM v4 on audio.cpp")])
    async def test_the_offer_carries_name_licence_size_source_and_purpose(self, host, key, display, licence, source,
                                                                          name, size, purpose):
        await host.service.maybe_emit_required(key, purpose="p", consequence_if_declined="c")
        [payload] = host.api.named("model_download_required")
        assert payload["model_name"] == key and payload["display_name"] == display
        assert payload["licence"]["key"] == licence and payload["source"] == source
        assert payload["file_count"] == 1
        assert payload["missing_files"] == [{"name": name, "size_bytes": size}]
        assert purpose in mds._OTHER_DOWNLOADS[key].purpose_of(mds._OTHER_DOWNLOADS[key].download_config(host.settings))
        assert "another precision in the engine settings" in mds._OTHER_DOWNLOADS[key].purpose_of(None)

    @pytest.mark.asyncio
    async def test_the_chosen_precision_changes_the_offer(self, host):
        host.settings.set("music", "audiocpp_qwen3_asr_precision", "f16")
        await host.service.maybe_emit_required(QWEN_KEY, purpose="p", consequence_if_declined="c")
        [payload] = host.api.named("model_download_required")
        assert payload["display_name"] == "Qwen3-ASR 1.7B (F16) for audio.cpp"
        assert payload["missing_files"][0]["name"] == "Qwen3-ASR-1.7B-GGUF/qwen3-asr-1.7b-f16.gguf"


class TestGigaamVad:
    FILE = "GigaAM-VAD-GGUF/gigaam-vad-f32.gguf"
    SIZE = 5387648
    KEY = "audiocpp-gigaam-vad-models"

    def test_it_is_pinned_to_the_file_the_docs_name_not_the_v4_one(self):
        [(precision, f)] = mmf.AUDIOCPP_GIGAAM_VAD_MODELS.PRECISIONS.items()
        assert precision == "f32" and f.role == "f32"
        assert f.repo == "amx-community/GigaAM-v4-GGUF" and f.revision == "02bb829817f9ae563a8ca8c6b91bb42f62e11524"
        assert f.name == "gigaam-vad-f32.gguf" and f.target == self.FILE and f.size == self.SIZE
        assert f.sha256 == "e520dc4193fc5f9f15f2a995db6341690368569b97c52b277fd3b8762bfd4cef"
        assert "v4-vad" not in f.name and f.target == ac.GIGAAM_VAD_PACKAGE.as_posix()
        assert mmf.for_package("gigaam_vad") is mmf.AUDIOCPP_GIGAAM_VAD_MODELS is mds._OTHER_DOWNLOADS[self.KEY]
        assert mmf.for_package("gigaam_asr") is not mmf.AUDIOCPP_GIGAAM_VAD_MODELS
        assert ac.package_licence("gigaam_vad") == "mit"

    def test_it_has_no_setting_and_the_download_names_f32_whatever_the_neighbours_say(self):
        assert not hasattr(ac.AudioCppConfig, "gigaam_vad_precision")
        settings = SimpleNamespace(get=lambda s, k, f=None: "q8_0" if k == "audiocpp_gigaam_asr_precision" else f,
                                   dpc_home_dir="x")
        assert mmf.AUDIOCPP_GIGAAM_VAD_MODELS.download_config(settings)["precision"] == "f32"
        assert mmf.AUDIOCPP_GIGAAM_ASR_MODELS.download_config(settings)["precision"] == "q8_0"

    def test_the_row_registration_and_problem(self, tmp_path):
        home, engine = _engine(tmp_path)
        row = _row(engine, "gigaam_vad")
        assert row["name"] == "GigaAM VAD" and row["setting"] is None and row["precision"] == "f32"
        assert row["download_name"] == self.KEY and row["present"] is False
        assert row["missing_files"] == [{"name": "gigaam-vad-f32.gguf", "size_bytes": self.SIZE}]
        reg = engine.gigaam_vad_registration()
        assert (reg.id, reg.family, reg.task) == ("gigaam_vad", "gigaam_vad", "vad")
        assert reg.path == ac.default_models_dir(home) / self.FILE
        assert "no GigaAM VAD package (F32)" in engine.gigaam_vad_problem()
        assert "gigaam_vad" not in {m.id for m in engine._models_for_start()}
        _put(home, self.FILE, self.SIZE)
        assert engine.gigaam_vad_problem() is None and _row(engine, "gigaam_vad")["present"] is True
        assert "gigaam_vad" in {m.id for m in engine._models_for_start()}
        _put(home, self.FILE, self.SIZE - 1)          # a neighbouring size is not complete
        assert _row(engine, "gigaam_vad")["present"] is False

    @pytest.mark.asyncio
    async def test_the_offer_names_it_without_a_precision(self, host):
        await host.service.maybe_emit_required(self.KEY, purpose="p", consequence_if_declined="c")
        [payload] = host.api.named("model_download_required")
        assert payload["display_name"] == "GigaAM VAD for audio.cpp"
        assert payload["licence"]["key"] == "mit" and payload["source"] == "amx-community/GigaAM-v4-GGUF"
        assert payload["missing_files"] == [{"name": "gigaam-vad-f32.gguf", "size_bytes": self.SIZE}]
        models = mmf.AUDIOCPP_GIGAAM_VAD_MODELS
        assert models.display_name_of({"precision": "q8_0"}) == "GigaAM VAD for audio.cpp"
        assert models.PURPOSE.startswith("Finding where speech is in a recording with GigaAM VAD on audio.cpp")
        assert "another precision" not in models.purpose_of(None)
