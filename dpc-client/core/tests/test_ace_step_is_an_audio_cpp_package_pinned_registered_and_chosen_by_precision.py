"""ACE-STEP-RUNS-ON-ACESTEP-CPP-AND-ITS-AUDIO-CPP-ROUTES-ARE-UNCHECKED, first slice: ACE-Step 1.5 Turbo is an audio.cpp
package (family `ace_step`, task `gen`, one self-contained GGUF per precision) that DPC pins by repository, commit,
sha256 and size, downloads through the consent dialog, registers on the server and loads at the precision
`[music] audiocpp_ace_step_precision` chooses (BF16, audio.cpp's own default, or Q8_0). The files acestep.cpp runs are
another layout and cannot serve it. `ace_step_problem` is the one rule the runner, the door and the capability report
ask. The server is `_fake_audiocpp_server.py` in its `ace_step` mode.
"""

import base64
import json
import re
import struct
from pathlib import Path

import httpx
import pytest

from dpc_client_core.managers import music_model_fetcher as mmf
from dpc_client_core.music import audiocpp as ac
from dpc_client_core.music.audiocpp import ModelRegistration, read_config
from dpc_client_core.settings import Settings
from tests.test_the_audio_cpp_server_is_started_by_dpc_and_unloads_its_model_when_it_lets_go_of_the_card import (
    fake_env, install_binary, make_engine, pin_stand_in, starts,
)

PACKAGE_BYTES = b"GGUF ace-step stand-in"


def _package(models_dir: Path, precision: str = "bf16", monkeypatch=None, data: bytes = PACKAGE_BYTES) -> Path:
    path = models_dir / ac.ACE_STEP_PRECISIONS[precision].package
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if monkeypatch is not None:
        pin_stand_in(monkeypatch, path, "ace_step", precision)
    return path


def wav48(frames: int, channels: int = 2, rate: int = 48000, sample: int = 0) -> bytes:
    data = struct.pack("<h", sample) * (frames * channels)
    return (b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVEfmt " +
            struct.pack("<IHHIIHH", 16, 1, channels, rate, rate * 2 * channels, 2 * channels, 16) +
            b"data" + struct.pack("<I", len(data)) + data)


# -- the pins -------------------------------------------------------------------------------------


class TestThePins:
    def test_both_precisions_are_pinned_by_commit_sha256_and_size_in_audio_cpps_own_repository(self):
        models = mmf.AUDIOCPP_ACE_STEP_MODELS
        assert set(models.PRECISIONS) == {"q8_0", "bf16"} == set(ac.ACE_STEP_PRECISIONS)
        for precision, f in models.PRECISIONS.items():
            assert (f.repo, f.revision, f.role) == ("audio-cpp/audio.cpp-gguf", mmf.AUDIOCPP_GGUF_REVISION, precision)
            assert re.fullmatch(r"[0-9a-f]{40}", f.revision) and re.fullmatch(r"[0-9a-f]{64}", f.sha256)
            assert f.url() == f"https://huggingface.co/{f.repo}/resolve/{f.revision}/{f.name}"
            assert "/resolve/main/" not in f.url()
        # The figures are Hugging Face's `lfs` fields of the pinned commit's tree listing, read 2026-12-20.
        assert (models.PRECISIONS["bf16"].size, models.PRECISIONS["q8_0"].size) == (10090406336, 6185468096)

    def test_each_pin_lands_where_the_engine_loads_that_precision_and_names_audio_cpps_own_file(self):
        models = mmf.AUDIOCPP_ACE_STEP_MODELS
        assert {p: f.target for p, f in models.PRECISIONS.items()} == {
            p: o.package.as_posix() for p, o in ac.ACE_STEP_PRECISIONS.items()}
        # audio.cpp's model_specs/ace_step.json: `ace_step_turbo_bf16` and `ace_step_turbo_q8_0`.
        assert models.PRECISIONS["bf16"].target == "ACE-Step1.5-GGUF/turbo/ace-step-1.5-turbo-bf16.gguf"
        assert models.PRECISIONS["q8_0"].target == "ACE-Step1.5-GGUF/turbo/ace-step-1.5-turbo-q8_0.gguf"
        # The filename picks the Turbo DiT (src/models/ace_step/loader.cpp:28), so no load option is needed.
        assert all("turbo" in o.package.name for o in ac.ACE_STEP_PRECISIONS.values())

    def test_the_default_is_audio_cpps_own_and_no_vram_is_guessed(self):
        assert ac.ACE_STEP_DEFAULT_PRECISION == mmf.AUDIOCPP_ACE_STEP_MODELS.DEFAULT_PRECISION == "bf16"
        assert {p: o.vram_mib for p, o in ac.ACE_STEP_PRECISIONS.items()} == {"q8_0": None, "bf16": 17400}   # BF16 measured live 2026-12-21; Q8_0 not run
        assert "sampling can fail" in ac.ACE_STEP_PRECISIONS["q8_0"].vram_note

    def test_the_licence_is_the_models_mit_at_the_pinned_revision(self):
        licence = mmf.AUDIOCPP_ACE_STEP_MODELS.LICENCE
        assert licence["key"] == ac.ACE_STEP_LICENCE == "mit"
        assert licence["url"] == ("https://huggingface.co/audio-cpp/audio.cpp-gguf/blob/"
                                  f"{mmf.AUDIOCPP_GGUF_REVISION}/README.md")
        assert ac.package_licence(ac.ACE_STEP_FAMILY) == "mit"
        assert ac.package_source_url(ac.ACE_STEP_FAMILY, "bf16").endswith(
            f"/blob/{mmf.AUDIOCPP_GGUF_REVISION}/ACE-Step1.5-GGUF/turbo/ace-step-1.5-turbo-bf16.gguf")

    def test_the_download_has_its_own_name_and_the_old_acestep_set_is_not_touched(self):
        assert mmf.for_engine("ace_step") is mmf.AUDIOCPP_ACE_STEP_MODELS
        assert mmf.for_package("ace_step") is mmf.AUDIOCPP_ACE_STEP_MODELS
        assert mmf.AUDIOCPP_ACE_STEP_MODELS.DOWNLOAD_NAME == "audiocpp-ace-step-models"
        assert mmf.for_engine("acestep") is mmf.ACESTEP_MODELS      # acestep.cpp's four files, as before
        assert mmf.for_package("ace_music") is mmf.AUDIOCPP_ACE_MUSIC_MODELS
        assert mmf.AUDIOCPP_ACE_STEP_MODELS.NAME == "ACE-Step 1.5 Turbo"

    def test_acestep_cpps_files_are_another_layout_and_cannot_serve_audio_cpps_family(self):
        # acestep.cpp's DiT, LM, text encoder and VAE are four GGUFs of their own architectures, and the planner is
        # the 4B LM; audio.cpp's family loads one GGUF holding all four under its own namespaces (1.7B planner).
        assert {f.role for f in mmf.ACESTEP_MODELS.FILES} == {"lm", "dit", "text_encoder", "vae"}
        assert {f.name for f in mmf.ACESTEP_MODELS.FILES}.isdisjoint({f.name for f in mmf.AUDIOCPP_ACE_STEP_MODELS.FILES})
        assert len(mmf.AUDIOCPP_ACE_STEP_MODELS.FILES) == 2 and all(
            f.size > 6_000_000_000 for f in mmf.AUDIOCPP_ACE_STEP_MODELS.FILES)


# -- the setting -----------------------------------------------------------------------------------


@pytest.mark.parametrize("written,chosen", [(None, "bf16"), ("", "bf16"), ("q8_0", "q8_0"), ("BF16", "bf16"),
                                            ("Q8_0", "q8_0")])
def test_the_precision_follows_the_setting_and_loads_that_packages_file(tmp_path, written, chosen):
    engine = make_engine(tmp_path, {} if written is None else {"audiocpp_ace_step_precision": written})
    assert engine.ace_step_precision().precision == chosen
    assert engine.package_path(engine.ace_step_precision().package).name == f"ace-step-1.5-turbo-{chosen}.gguf"
    # The neighbour's setting is its own.
    assert engine.ace_music_precision().precision == "q8_0"


@pytest.mark.parametrize("bad", ["f16", "q4_0", "8", "turbo"])
def test_a_word_audio_cpp_does_not_offer_for_the_package_falls_back_to_the_default(tmp_path, bad, caplog):
    engine = make_engine(tmp_path, {"audiocpp_ace_step_precision": bad})
    assert engine.ace_step_precision().precision == "bf16"
    assert "audiocpp_ace_step_precision" in caplog.text and "not a precision audio.cpp offers" in caplog.text


def test_the_form_saves_the_precision_and_refuses_a_word_the_package_lacks(tmp_path, monkeypatch):
    monkeypatch.setenv("DPC_HOME", str(tmp_path))
    settings = Settings(tmp_path)
    assert settings.get_music_settings()["audiocpp_ace_step_precision"] == "bf16"
    settings.set_music_settings(audiocpp_ace_step_precision="Q8_0")
    assert Settings(tmp_path).get_music_settings()["audiocpp_ace_step_precision"] == "q8_0"
    assert settings.get_music_settings()["audiocpp_ace_music_precision"] == "q8_0"   # the neighbour is untouched
    with pytest.raises(ValueError, match="music.audiocpp_ace_step_precision"):
        settings.set_music_settings(audiocpp_ace_step_precision="f16")
    assert Settings(tmp_path).get_music_settings()["audiocpp_ace_step_precision"] == "q8_0"   # nothing written
    with pytest.raises(ValueError, match="music.audiocpp_ace_step_precision"):
        settings.set_music_settings(audiocpp_ace_step_precision=8)


def test_the_download_reads_the_chosen_precision_from_the_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("DPC_HOME", str(tmp_path))
    settings = Settings(tmp_path)
    assert mmf.AUDIOCPP_ACE_STEP_MODELS.download_config(settings)["precision"] == "bf16"
    settings.set_music_settings(audiocpp_ace_step_precision="q8_0")
    config = mmf.AUDIOCPP_ACE_STEP_MODELS.download_config(Settings(tmp_path))
    assert config["precision"] == "q8_0"
    assert mmf.AUDIOCPP_ACE_STEP_MODELS.files(config) == (mmf.AUDIOCPP_ACE_STEP_MODELS.PRECISIONS["q8_0"],)
    assert "ACE-Step 1.5 Turbo (Q8_0) for audio.cpp" == mmf.AUDIOCPP_ACE_STEP_MODELS.display_name_of(config)
    # ACE Music's choice did not move with it.
    assert mmf.AUDIOCPP_ACE_MUSIC_MODELS.download_config(Settings(tmp_path))["precision"] == "q8_0"


# -- the rule: server and package ------------------------------------------------------------------


@pytest.mark.parametrize("binary,package,problem", [
    (True, True, None),
    (True, False, "audio.cpp has no ACE-Step 1.5 Turbo package (BF16); download it with its Download button in the "
                  "Music Player's engine settings, beside the audio.cpp fields"),
    (False, True, "audio.cpp is not installed: DPC does not download the audio.cpp server yet (a later DPC release "
                  "publishes its own build); set [music] audiocpp_binary to an audiocpp_server"),
    (False, False, "audio.cpp is not installed: DPC does not download the audio.cpp server yet (a later DPC release "
                   "publishes its own build); set [music] audiocpp_binary to an audiocpp_server"),
], ids=["both here", "no package", "no server", "neither"])
def test_ace_step_runs_on_audio_cpp_only_with_the_server_and_its_package(tmp_path, binary, package, problem):
    home = tmp_path / "dpc"
    if binary:
        install_binary(home)
    if package:
        _package(ac.default_models_dir(home))
    engine = make_engine(home)
    assert engine.ace_step_problem() == problem
    assert str(tmp_path) not in (problem or "") and tmp_path.name not in (problem or "")


def test_the_package_of_the_other_precision_does_not_count(tmp_path):
    home = tmp_path / "dpc"
    install_binary(home)
    _package(ac.default_models_dir(home), "q8_0")
    assert "(BF16)" in make_engine(home).ace_step_problem()                                   # the default is chosen
    assert make_engine(home, {"audiocpp_ace_step_precision": "q8_0"}).ace_step_problem() is None


def test_another_audio_cpp_package_in_the_folder_is_not_ace_steps(tmp_path):
    home = tmp_path / "dpc"
    install_binary(home)
    path = ac.default_models_dir(home) / ac.ACE_MUSIC_PACKAGE
    path.parent.mkdir(parents=True)
    path.write_bytes(b"GGUF ace music stand-in")
    engine = make_engine(home)
    assert engine.ace_music_problem() is None and engine.ace_step_problem() is not None


# -- the registration and the packages table ------------------------------------------------------------


def test_the_registration_is_family_ace_step_task_gen_and_lazy(tmp_path):
    home = tmp_path / "dpc"
    package = _package(ac.default_models_dir(home))
    engine = make_engine(home)
    reg = engine.ace_step_registration()
    assert (reg.id, reg.family, reg.task, reg.mode, reg.path) == ("ace_step", "ace_step", "gen", "offline", package)
    assert reg.as_config() == {"id": "ace_step", "family": "ace_step", "path": str(package), "task": "gen",
                               "mode": "offline", "lazy": True}
    other = make_engine(home, {"audiocpp_ace_step_precision": "q8_0"}).ace_step_registration()
    assert other.path.name == "ace-step-1.5-turbo-q8_0.gguf"


@pytest.mark.asyncio
async def test_a_start_registers_the_package_when_it_is_here_and_not_when_it_is_not(tmp_path, monkeypatch):
    rec = tmp_path / "rec"
    fake_env(monkeypatch, rec, "ace_step")
    home = tmp_path / "dpc"
    install_binary(home)
    engine = make_engine(home)
    ace_music = ac.default_models_dir(home) / ac.ACE_MUSIC_PACKAGE
    ace_music.parent.mkdir(parents=True)
    ace_music.write_bytes(b"GGUF ace music stand-in")
    package = _package(ac.default_models_dir(home), "q8_0")     # the wrong precision for the default
    try:
        await engine.start()
        assert [m["id"] for m in starts(rec)[-1]["config"]["models"]] == ["ace_music"]
        await engine.stop("ui_stop")
        package = _package(ac.default_models_dir(home))
        await engine.start()
        models = {m["id"]: m for m in starts(rec)[-1]["config"]["models"]}
        assert sorted(models) == ["ace_music", "ace_step"]
        assert Path(models["ace_step"]["path"]) == package and models["ace_step"]["lazy"] is True
        assert models["ace_step"]["family"] == "ace_step" and models["ace_step"]["task"] == "gen"
    finally:
        await engine.shutdown()


def test_the_packages_table_has_the_row_with_its_choice_pins_and_its_own_setting(tmp_path, monkeypatch):
    home = tmp_path / "dpc"
    _package(ac.default_models_dir(home), "bf16", monkeypatch)   # pinned as it is: complete, not only present
    rows = {(r["family"], r["backbone"]): r for r in make_engine(home).packages()}
    row = rows[("ace_step", None)]
    assert (row["name"], row["precision"], row["offered"], row["present"]) == ("ACE-Step 1.5 Turbo", "bf16", True, True)
    assert row["install_key"] == "ace_step" and row["download_name"] == "audiocpp-ace-step-models"
    # The engine settings' form binds the row to its own key, never to ACE Music's (team chat 1013-1015).
    assert row["setting"] == "audiocpp_ace_step_precision"
    assert {p["precision"]: (p["size_bytes"], p["vram_mib"], p["present"]) for p in row["precisions"]} == {
        "q8_0": (6185468096, None, False), "bf16": (len(PACKAGE_BYTES), 17400, True)}
    assert row["licence"]["key"] == "mit"
    install = make_engine(home).package_install_info("ace_step")
    assert install["model_files_present"] is True and install["download_name"] == "audiocpp-ace-step-models"
    # A file of another size than the pin is present for routing but not complete: the download is offered again.
    other = tmp_path / "other"
    _package(ac.default_models_dir(other), "bf16", data=b"truncated")
    assert make_engine(other).package_install_info("ace_step")["model_files_present"] is False


# -- the stand-in server's ace_step mode, which the other tests lean on ------------------------------------------------


async def _serve(tmp_path, monkeypatch, modes="ace_step"):
    rec = tmp_path / "rec"
    fake_env(monkeypatch, rec, modes)
    home = tmp_path / "dpc"
    install_binary(home)
    engine = make_engine(home)
    package = _package(ac.default_models_dir(home))
    await engine.start(models=[engine.ace_step_registration()])
    return engine, package, rec


async def _post(engine, body):
    # The server DPC starts has an API key (`AudioCppServer._api_key`): a direct call carries it as DPC's own do.
    async with httpx.AsyncClient(timeout=10, headers={"Authorization": f"Bearer {engine._api_key}"}) as client:
        return await client.post(engine.base_url + "/v1/tasks/run", json=body)


@pytest.mark.asyncio
async def test_the_stand_in_answers_each_route_as_audio_cpp_does(tmp_path, monkeypatch):
    engine, _package_path, _rec = await _serve(tmp_path, monkeypatch)
    source = tmp_path / "source.wav"
    source.write_bytes(wav48(48000 * 2))
    try:
        ok = await _post(engine, {"model": "ace_step", "request": {"text": "x", "duration_sec": 3.0, "seed": 7}})
        assert ok.status_code == 200
        wav = base64.b64decode(ok.json()["audio"])
        assert struct.unpack("<I", wav[24:28])[0] == 48000 and len(wav) == 44 + 3 * 48000 * 4
        cover = await _post(engine, {"model": "ace_step", "request": {
            "text": "x", "task_route": "cover", "audio": str(source), "seed": 9}})
        assert len(base64.b64decode(cover.json()["audio"])) == 44 + 2 * 48000 * 4   # as long as the source
        repaint = await _post(engine, {"model": "ace_step", "request": {
            "text": "x", "task_route": "repaint", "audio": str(source), "repaint_start": 0.5, "repaint_end": 1.5}})
        assert repaint.status_code == 200
        # What audio.cpp refuses, the stand-in refuses with the status it answers.
        for request, status in (
                ({"text": "x", "task_route": "cover"}, 500),                                          # no source
                ({"text": "x", "task_route": "repaint", "audio": str(source)}, 500),                   # no window
                ({"text": "x", "task_route": "repaint", "audio": str(source),
                  "repaint_start": 1.5, "repaint_end": 0.5}, 500),                                    # backwards
                ({"text": "x", "task_route": "teleport"}, 500),                                       # no such route
                ({"task_route": "text2music"}, 400),                                                  # no caption
                ({"text": "x", "seed": 4294967296}, 400),                                             # past uint32
                ({"text": "x", "seed": -1}, 400)):
            answer = await _post(engine, {"model": "ace_step", "request": request})
            assert answer.status_code == status, (request, answer.text)
        mono = tmp_path / "mono.wav"
        mono.write_bytes(wav48(48000, channels=1))
        assert (await _post(engine, {"model": "ace_step", "request": {
            "text": "x", "task_route": "cover", "audio": str(mono)}})).status_code == 400   # not stereo 48 kHz
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_the_stand_in_leaves_other_families_to_their_modes(tmp_path, monkeypatch):
    engine, _p, _r = await _serve(tmp_path, monkeypatch, modes="")      # no ace_step mode: the generic answer
    try:
        answer = await _post(engine, {"model": "ace_step", "request": {"text": "x"}})
        assert answer.status_code == 200 and "named_audio_outputs" in answer.json()
    finally:
        await engine.shutdown()


def test_the_registration_dataclass_is_what_the_server_config_takes():
    reg = ModelRegistration("ace_step", Path("x.gguf"), "ace_step", "gen")
    assert json.loads(json.dumps(reg.as_config()))["family"] == "ace_step"
    assert read_config(lambda s, k, f=None: f, Path("home")).ace_step_precision == "bf16"
