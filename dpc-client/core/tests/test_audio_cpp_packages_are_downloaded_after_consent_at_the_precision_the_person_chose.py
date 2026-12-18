"""ADR-058 decision 5 and ADR-051's amendments of 2026-12-12 and 2026-12-17: audio.cpp's model packages
(Mel-Band RoFormer, ACE Music V1 Flash) come through the model download consent dialog, pinned per
precision, at the precision the person chose in `[music]`.

Every precision audio.cpp offers is pinned by repository, commit, sha256 and size
(`managers/music_model_fetcher.py` `AudioCppPackageSet`); the download brings the one
`[music] audiocpp_<package>_precision` names into `[music] audiocpp_models_dir`, continuing a cut file
and refusing one whose sha256 differs; the engine loads the chosen precision's file
(`music/audiocpp.py`), and the capability report's reason changes once the download is done.

No internet and nothing under `~/.dpc`: the local Hugging Face stand-in of the music fetcher's own test
serves small files, and the packages' pins are swapped for small ones where a download runs.
"""

import dataclasses
import hashlib
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from dpc_client_core.managers import music_model_fetcher as mmf
from dpc_client_core.model_download_service import ModelDownloadService
from dpc_client_core.music import audiocpp as ac
from dpc_client_core.music import job_schemas as js
from dpc_client_core.music import provenance as mp_prov
from dpc_client_core.music.capabilities import EngineStatus, MusicCapabilities
from dpc_client_core.music.jobs import MusicJobStore
from dpc_client_core.service import CoreService
from dpc_client_core.settings import Settings
from tests._music_job_commands_helpers import Service, without_tools
from tests.test_a_music_engines_model_files_are_downloaded_after_consent_resume_a_cut_and_show_their_licence import (  # noqa: E501
    FakeApi, _blob, _pin, site,  # noqa: F401  (`site` is a fixture)
)
from tests.test_a_text_job_on_ace_music_runs_on_audio_cpp_one_request_per_variant import (
    _flac_stubs, _recorded, _runner,
)
from tests.test_the_audio_cpp_server_is_started_by_dpc_and_unloads_its_model_when_it_lets_go_of_the_card import (
    fake_env, install_binary, make_engine, pin_stand_in, starts,
)

PACKAGES = (mmf.AUDIOCPP_MEL_BAND_ROFORMER_MODELS, mmf.AUDIOCPP_ACE_MUSIC_MODELS)


def _caps(engine) -> MusicCapabilities:
    stopped = lambda: EngineStatus(state="stopped", reason="ok", supervised=True)  # noqa: E731
    return MusicCapabilities(engines={js.ENGINE_YUE2: stopped, js.ENGINE_ACESTEP: stopped, ac.KEY: engine},
                             ffmpeg_probe=lambda: True)


def _small(monkeypatch, site, models, sizes=None):
    """Swap a package set's pins for small files the stand-in serves, one per precision."""
    pins = {}
    for i, (precision, real) in enumerate(models.PRECISIONS.items()):
        data = _blob((sizes or {}).get(precision, 40_000 + 1000 * i), seed=i + 3)
        pins[precision] = _pin(site, real.name, data, real.target, precision)
    monkeypatch.setattr(models, "PRECISIONS", pins)
    monkeypatch.setattr(models, "FILES", tuple(pins.values()))
    return pins


# -- the pins -----------------------------------------------------------------------------------


class TestThePins:
    def test_every_precision_is_pinned_by_repo_commit_sha256_and_size_at_the_commit_not_main(self):
        for models in PACKAGES:
            for precision, f in models.PRECISIONS.items():
                assert f.role == precision
                assert len(f.revision) == 40 and int(f.revision, 16) >= 0
                assert len(f.sha256) == 64 and int(f.sha256, 16) >= 0
                assert f.size > 100_000_000
                assert f.url() == f"https://huggingface.co/{f.repo}/resolve/{f.revision}/{f.name}"
                assert "/resolve/main/" not in f.url()

    def test_the_repositories_are_the_ones_audio_cpps_model_manager_downloads_from(self):
        assert {f.repo for f in mmf.AUDIOCPP_MEL_BAND_ROFORMER_MODELS.FILES} == {"audio-cpp/audio.cpp-gguf"}
        assert {f.repo for f in mmf.AUDIOCPP_ACE_MUSIC_MODELS.FILES} == {"audio-cpp/ACE-Music-V1-Flash-GGUF"}

    def test_each_pin_lands_where_the_engine_loads_that_precision(self):
        for models, offered in ((mmf.AUDIOCPP_MEL_BAND_ROFORMER_MODELS, ac.MEL_BAND_ROFORMER_PRECISIONS),
                                (mmf.AUDIOCPP_ACE_MUSIC_MODELS, ac.ACE_MUSIC_PRECISIONS)):
            assert set(models.PRECISIONS) == set(offered)
            assert {p: f.target for p, f in models.PRECISIONS.items()} == {
                p: o.package.as_posix() for p, o in offered.items()}

    def test_the_defaults_are_the_owners_precisions_and_only_measured_vram_has_a_figure(self):
        assert (ac.MEL_BAND_ROFORMER_DEFAULT_PRECISION, ac.ACE_MUSIC_DEFAULT_PRECISION) == ("f16", "q8_0")
        assert mmf.AUDIOCPP_MEL_BAND_ROFORMER_MODELS.DEFAULT_PRECISION == "f16"
        assert mmf.AUDIOCPP_ACE_MUSIC_MODELS.DEFAULT_PRECISION == "q8_0"
        assert {p: o.vram_mib for p, o in ac.MEL_BAND_ROFORMER_PRECISIONS.items()} == {"q8_0": None, "f16": 1792}
        assert {p: o.vram_mib for p, o in ac.ACE_MUSIC_PRECISIONS.items()} == {"q4_0": None, "q8_0": 9523, "f16": None}

    def test_the_licences_say_what_the_dialog_must(self):
        mel = mmf.AUDIOCPP_MEL_BAND_ROFORMER_MODELS.LICENCE
        assert mel["key"] == "mit" and "commercial use allowed" in mel["note"]
        ace = mmf.AUDIOCPP_ACE_MUSIC_MODELS.LICENCE
        assert ace["key"] == ac.ACE_MUSIC_LICENCE
        assert ace["url"] == ("https://huggingface.co/audio-cpp/ACE-Music-V1-Flash-GGUF/blob/"
                              f"{mmf.ACE_MUSIC_REVISION}/LICENSE")
        assert "ACE Music" in ace["note"] and "acemusic.ai" in ace["note"]
        assert "USD 500,000" in ace["note"] and "separate licence" in ace["note"]


# -- the download -------------------------------------------------------------------------------


class TestTheDownload:
    def test_only_the_chosen_precision_is_fetched_and_a_cut_is_continued_with_a_range(self, site, tmp_path,
                                                                                    monkeypatch):
        models = mmf.AUDIOCPP_MEL_BAND_ROFORMER_MODELS
        pins = _small(monkeypatch, site, models)
        q8 = pins["q8_0"]
        site.cut[q8.name], site.cuts[q8.name] = 1500, 1
        config = {"models_dir": str(tmp_path), "precision": "q8_0"}
        assert models.size_bytes(config) == q8.size
        models.download(config=config)
        assert (tmp_path / q8.target).read_bytes() == site.files[q8.name]
        assert not (tmp_path / pins["f16"].target).exists()
        assert [r for r in site.requests if r[0] == q8.name] == [(q8.name, None), (q8.name, "bytes=1500-")]
        assert models.is_present(config) and not models.is_present({**config, "precision": "f16"})

    def test_a_sha256_mismatch_refuses_and_deletes_the_partial(self, site, tmp_path, monkeypatch):
        models = mmf.AUDIOCPP_ACE_MUSIC_MODELS
        pins = _small(monkeypatch, site, models)
        bad = dataclasses.replace(pins["q8_0"], sha256=hashlib.sha256(b"other").hexdigest())
        monkeypatch.setitem(models.PRECISIONS, "q8_0", bad)
        config = {"models_dir": str(tmp_path), "precision": "q8_0"}
        with pytest.raises(ValueError, match="sha256 mismatch"):
            models.download(config=config)
        dest = tmp_path / bad.target
        assert not dest.exists() and not mmf._part_of(dest, bad).exists()
        assert not list(dest.parent.glob("*.part"))

    def test_an_unknown_precision_in_the_config_downloads_the_default(self, tmp_path):
        models = mmf.AUDIOCPP_ACE_MUSIC_MODELS
        assert models.files({"models_dir": str(tmp_path), "precision": "bf16"}) == (models.PRECISIONS["q8_0"],)
        assert models.files({"models_dir": str(tmp_path), "precision": "f16"}) == (models.PRECISIONS["f16"],)


# -- the setting --------------------------------------------------------------------------------


class TestTheSetting:
    @pytest.mark.parametrize("written,chosen", [("", "q8_0"), ("f16", "f16"), ("Q4_0", "q4_0"), (" f16 ", "f16")],
                             ids=["empty = default", "f16", "case ignored", "spaces ignored"])
    def test_the_setting_names_the_package_the_engine_loads(self, tmp_path, written, chosen):
        engine = make_engine(tmp_path, {"audiocpp_ace_music_precision": written})
        assert engine.ace_music_precision().precision == chosen
        assert engine.package_path(engine.ace_music_precision().package) == (
            ac.default_models_dir(tmp_path) / ac.ACE_MUSIC_PRECISIONS[chosen].package)

    @pytest.mark.parametrize("key,written,default", [
        ("audiocpp_ace_music_precision", "bf16", "q8_0"),
        ("audiocpp_mel_band_roformer_precision", "q4_0", "f16"),   # offered for ACE Music, not for Mel-Band
    ])
    def test_an_unknown_precision_falls_back_to_the_default_with_a_warning(self, tmp_path, caplog, key, written,
                                                                            default):
        with caplog.at_level(logging.WARNING, logger="dpc_client_core.music.audiocpp"):
            engine = make_engine(tmp_path, {key: written})
        got = (engine.ace_music_precision() if "ace" in key else engine.mel_band_roformer_precision()).precision
        assert got == default
        assert any(key in r.getMessage() and written in r.getMessage() for r in caplog.records)

    def test_the_settings_form_writes_a_precision_audio_cpp_offers_and_refuses_another(self, tmp_path):
        settings = Settings(tmp_path)
        assert settings.get_music_settings()["audiocpp_ace_music_precision"] == "q8_0"
        assert settings.get_music_settings()["audiocpp_mel_band_roformer_precision"] == "f16"
        settings.set_music_settings(audiocpp_ace_music_precision="F16", audiocpp_mel_band_roformer_precision="q8_0")
        fresh = Settings(tmp_path)
        assert fresh.get_music_settings()["audiocpp_ace_music_precision"] == "f16"
        assert fresh.get_music_settings()["audiocpp_mel_band_roformer_precision"] == "q8_0"
        with pytest.raises(ValueError, match="music.audiocpp_mel_band_roformer_precision"):
            fresh.set_music_settings(audiocpp_mel_band_roformer_precision="q4_0")
        with pytest.raises(ValueError, match="music.audiocpp_ace_music_precision"):
            fresh.set_music_settings(audiocpp_ace_music_precision=8)

    def test_the_yue2_precision_is_saved_from_the_form_and_a_word_no_yue2_package_offers_is_refused(self, tmp_path):
        settings = Settings(tmp_path)
        assert settings.get_music_settings()["audiocpp_yue2_precision"] == "q8_0"
        settings.set_music_settings(audiocpp_yue2_precision="BF16")
        fresh = Settings(tmp_path)
        assert fresh.get_music_settings()["audiocpp_yue2_precision"] == "bf16"
        with pytest.raises(ValueError, match="music.audiocpp_yue2_precision"):
            fresh.set_music_settings(audiocpp_yue2_precision="q4_0")   # offered for ACE Music, not for YuE2
        assert Settings(tmp_path).get_music_settings()["audiocpp_yue2_precision"] == "bf16"

    def test_a_running_server_reads_the_precision_at_every_job(self, tmp_path):
        values = {"audiocpp_port": "0"}
        engine = make_engine(tmp_path)
        engine._config_source = lambda: ac.read_config(lambda s, k, f=None: values.get(k, f), tmp_path)
        engine.alive = lambda: True   # a running child keeps its config; the precision is per call
        values["audiocpp_ace_music_precision"] = "f16"
        assert engine.ace_music_precision().precision == "f16"
        assert engine.config.ace_music_precision == "q8_0"


@pytest.mark.asyncio
async def test_a_job_loads_the_chosen_precisions_file(tmp_path, monkeypatch):
    rec = tmp_path / "rec"
    fake_env(monkeypatch, rec, "ace_music")
    monkeypatch.setattr(mp_prov, "_DEVICE_CACHE", {"gpu": "Test GPU", "driver": "580.0", "source": "test"})
    without_tools(monkeypatch)
    home = tmp_path / "dpc"
    install_binary(home)
    engine = make_engine(home, {"audiocpp_ace_music_precision": "f16"})
    package = ac.default_models_dir(home) / ac.ACE_MUSIC_PRECISIONS["f16"].package
    package.parent.mkdir(parents=True, exist_ok=True)
    package.write_bytes(b"GGUF ace music f16 stand-in")
    pin_stand_in(monkeypatch, package, "ace_music", "f16")
    svc = Service(home)
    caps = _caps(engine)
    assert caps.report()["engines"]["acemusic"]["available"] is True
    store = MusicJobStore(home, capabilities=caps)
    store.open()
    job = store.create_job(js.GENERATE_FROM_TEXT, {"lyrics": None, "style": "piano", "variants": 1,
                                                   "duration_s": 10, "seed": 7, "engine": js.ENGINE_ACEMUSIC})
    runner = _runner(store, engine, svc, home)
    try:
        stubs = _flac_stubs()
        with stubs[0], stubs[1]:
            await runner.run_job(job["id"])
        assert store.get_job(job["id"])["state"] == js.REVIEW
        [start] = starts(rec)
        [load] = [m for m in start["config"]["models"] if m["id"] == "ace_music"]
        assert Path(load["path"]) == package and _recorded(rec, "models-load") == []
        assert len(store.list_takes(job["id"])) == 1
        [record] = [json.loads(p.read_text(encoding="utf-8"))
                    for p in (runner.generated_root / job["id"]).glob("*_v1.json")]
        assert record["models"][0]["file"] == "ace-music-v1-flash-f16.gguf"
        assert record["models"][0]["sha256"] == "sha256:" + hashlib.sha256(package.read_bytes()).hexdigest()
        assert record["models"][0]["source_url"].endswith(f"/blob/{mmf.ACE_MUSIC_REVISION}/ace-music-v1-flash-f16.gguf")
    finally:
        await engine.shutdown()
        await svc.stop_music_library()


# -- through the service: consent, then the reason changes ----------------------------------------


@pytest.fixture
def host(tmp_path):
    home = tmp_path / "home"
    settings = Settings(home)
    api = FakeApi()
    service = ModelDownloadService(llm_manager=None, settings=settings, local_api=api)
    install_binary(home)
    engine = make_engine(home)

    def pick(engine_key=None):
        assert engine_key == "audiocpp"
        return engine
    return SimpleNamespace(settings=settings, model_download_service=service, api=api, _music_engine=pick,
                           home=home, engine=engine)


class TestTheConsent:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("key,setting,written,label", [
        ("acemusic", "audiocpp_ace_music_precision", "", "Q8_0"),
        ("acemusic", "audiocpp_ace_music_precision", "q4_0", "Q4_0"),
        ("mel_band_roformer", "audiocpp_mel_band_roformer_precision", "", "F16"),
        ("yue2-rs-ftw-4.6b-v2", "audiocpp_yue2_precision", "", "Q8_0"),
        ("yue2-rs-ftw-4.6b", "audiocpp_yue2_precision", "bf16", "BF16"),
    ])
    async def test_the_dialog_names_the_chosen_precision_its_size_and_the_licence(self, host, key, setting,
                                                                                  written, label):
        if written:
            host.settings.set_music_settings(**{setting: written})
        models = mmf.AUDIOCPP_PACKAGE_SETS[key]
        out = await CoreService.install_music_model_files(host, key)
        assert out == {"status": "ok", "download_name": models.DOWNLOAD_NAME, "asked": True}
        [payload] = host.api.named("model_download_required")
        chosen = models.PRECISIONS[written or models.DEFAULT_PRECISION]
        assert payload["size_bytes"] == chosen.size
        # The precision is in the name, the size in its own line, the purpose one sentence (team chat 751).
        assert payload["display_name"] == f"{models.NAME} ({label}) for audio.cpp"
        assert "peak VRAM" in payload["purpose"] and "another precision in the engine settings" in payload["purpose"]
        assert setting not in payload["purpose"] and " GB" not in payload["purpose"]
        assert payload["licence"] == models.LICENCE
        assert Path(payload["cache_path"]) == host.home / "models" / "audio-cpp"
        assert host.api.named("model_download_started") == []

    @pytest.mark.asyncio
    async def test_no_server_no_dialog_and_the_answer_says_why(self, host):
        host.engine.config.binary.unlink()
        out = await CoreService.install_music_model_files(host, "acemusic")
        assert out["status"] == "error" and out["code"] == "program_missing"
        assert "audio.cpp" in out["message"] and host.api.named("model_download_required") == []

    @pytest.mark.asyncio
    async def test_the_capability_reason_changes_after_the_download_completes(self, host, site, monkeypatch):
        pins = _small(monkeypatch, site, mmf.AUDIOCPP_ACE_MUSIC_MODELS)
        caps = _caps(host.engine)
        before = caps.report()
        entry = before["engines"]["acemusic"]
        assert entry["state"] == "not_installed"
        assert entry["reason"].startswith("audio.cpp has no ACE Music V1 Flash package (Q8_0); download it")
        assert entry["install"] == {"binary_present": True, "model_files_present": False,
                                    "download_name": "audiocpp-ace-music-models"}
        [ace] = [p for p in before["audiocpp"]["packages"] if p["family"] == "ace_music"]
        assert (ace["precision"], ace["present"], ace["install_key"]) == ("q8_0", False, "acemusic")
        assert [(p["precision"], p["vram_mib"]) for p in ace["precisions"]] == [
            ("q4_0", None), ("q8_0", 9523), ("f16", None)]
        assert str(host.home) not in str(before)   # the report reaches peers

        assert (await CoreService.install_music_model_files(host, "acemusic"))["asked"] is True
        done = await host.model_download_service.download_model("audiocpp-ace-music-models")
        assert done == {"status": "success", "model_name": "audiocpp-ace-music-models"}
        landed = host.home / "models" / "audio-cpp" / "ACE-Music-V1-Flash-GGUF" / "ace-music-v1-flash-q8_0.gguf"
        assert landed.read_bytes() == site.files[pins["q8_0"].name]

        after = caps.report()["engines"]["acemusic"]
        assert (after["state"], after["available"]) == ("stopped", True)
        assert after["install"]["model_files_present"] is True
        again = await CoreService.install_music_model_files(host, "acemusic")
        assert again["asked"] is False
