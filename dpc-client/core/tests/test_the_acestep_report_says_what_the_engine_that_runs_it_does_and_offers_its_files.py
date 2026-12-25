"""Anti's and Zcode's reviews (team chat 1031, 1035): `engines.acestep.limits` and the install line name the engine that
runs ACE-Step now. audio.cpp runs it at the package's chosen precision, one variant per request; acestep.cpp at Q8, its
variants in one request. And when acestep.cpp's program is not here and audio.cpp's is, the model files offered are
audio.cpp's ACE-Step package (`install_key` `ace_step`), not acestep.cpp's `acestep-models`."""

import pytest

from dpc_client_core.music import audiocpp as ac
from dpc_client_core.music.capabilities import EngineStatus

from tests.test_a_text_job_on_ace_step_runs_on_audio_cpp_when_its_package_is_here_and_on_acestep_cpp_otherwise import (
    _caps,
)
from tests.test_ace_step_is_an_audio_cpp_package_pinned_registered_and_chosen_by_precision import _package
from tests.test_the_audio_cpp_server_is_started_by_dpc_and_unloads_its_model_when_it_lets_go_of_the_card import (
    install_binary, make_engine,
)


class _Cpp:
    """acestep.cpp's supervisor as the report reads it: a status, and `install_info`."""

    def __init__(self, binary_present, model_files_present=False, state="not_installed"):
        self.info = {"binary_present": binary_present, "model_files_present": model_files_present,
                     "download_name": "acestep-models"}
        self.state = state

    def __call__(self):
        return EngineStatus(state=self.state, reason="acestep.cpp stand-in", supervised=True)

    def install_info(self):
        return dict(self.info)


def _audio(tmp_path, monkeypatch, *, binary=True, package=True, precision="bf16"):
    home = tmp_path / "dpc"
    if binary:
        install_binary(home)
    if package:
        _package(ac.default_models_dir(home), precision, monkeypatch)
    return make_engine(home, {"audiocpp_ace_step_precision": precision})


@pytest.mark.parametrize("precision, quant", [("bf16", "BF16"), ("q8_0", "Q8_0")])
def test_the_limits_name_the_precision_and_the_batch_of_the_engine_that_runs_a_song_from_text(
        tmp_path, monkeypatch, precision, quant):
    limits = _caps(_audio(tmp_path, monkeypatch, precision=precision)).report()["engines"]["acestep"]["limits"]
    assert limits["dit_quant"] == quant and limits["synth_batch"] == "1 per variant, seed + variant index"
    assert limits["dit_model"] == "turbo" and limits["inference_steps"] == 8


@pytest.mark.parametrize("binary, package", [(True, False), (False, True), (False, False)])
def test_the_limits_are_acestep_cpps_own_where_audio_cpp_does_not_run_it(tmp_path, monkeypatch, binary, package):
    limits = _caps(_audio(tmp_path, monkeypatch, binary=binary, package=package)).report()["engines"]["acestep"]["limits"]
    assert limits["dit_quant"] == "BF16" and limits["synth_batch"] == "1 per variant, seed + variant index"
    assert limits["runs_on"] == "audio.cpp"


def test_acestep_cpp_not_installed_and_audio_cpp_here_offers_audio_cpps_package(tmp_path, monkeypatch):
    audio = _audio(tmp_path, monkeypatch, package=False)
    entry = _caps(audio, _Cpp(binary_present=False)).report()["engines"]["acestep"]
    assert entry["install"]["install_key"] == "ace_step" and entry["install"]["model_files_present"] is False
    assert entry["install"]["download_name"] != "acestep-models" and entry["install"]["binary_present"] is True


def test_acestep_cpp_here_keeps_its_own_install_line_whatever_audio_cpp_has(tmp_path, monkeypatch):
    audio = _audio(tmp_path, monkeypatch, package=False)
    entry = _caps(audio, _Cpp(binary_present=True)).report()["engines"]["acestep"]
    assert entry["install"]["install_key"] == "ace_step" and entry["install"]["binary_present"] is True


def test_neither_program_here_says_the_program_is_missing_through_acestep_cpps_line(tmp_path, monkeypatch):
    audio = _audio(tmp_path, monkeypatch, binary=False, package=False)
    entry = _caps(audio, _Cpp(binary_present=False)).report()["engines"]["acestep"]
    assert entry["install"]["binary_present"] is False and entry["install"]["install_key"] == "ace_step"
