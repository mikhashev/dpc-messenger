"""`check_params` agrees with the runner: audio.cpp takes at most one AR and one NAR adapter per job
(`runner.yue2_on_audiocpp`), so a stock job naming one dual-half (or 1 AR + 1 NAR) adapter passes when only
audio.cpp has the 3B package, while two conflicting adapters are refused with `field == "adapters"`."""

import pytest

from dpc_client_core.music import job_schemas as js
from tests.test_a_stock_yue2_job_runs_on_audio_cpp_when_its_3b_package_is_here import STOCK, _engine
from tests.test_a_yue2_job_with_an_rs_ftw_backbone_runs_on_audio_cpp import _caps

ADAPTER = {"name": "voice-a", "music": 0.4, "sound": 0.3}
ADAPTER_B = {"name": "voice-b", "music": 0.2, "sound": 0.5}


def _form(cpp_present, audiocpp_present):
    return {"backbones": {STOCK: {"present": cpp_present, "reason": "yue2-3b is missing",
                                  "audiocpp": {"present": audiocpp_present}}},
            "adapters": [{"name": "voice-a", "halves": ["music", "sound"]},
                         {"name": "voice-b", "halves": ["music", "sound"]}],
            "adapters_dir": "adapters"}


def _caps_with(tmp_path, monkeypatch, cpp_present, audiocpp_present):
    home, engine = _engine(tmp_path)
    caps = _caps(engine, "stopped")
    monkeypatch.setattr(caps, "_form_info", lambda key: _form(cpp_present, audiocpp_present))
    return caps


def test_one_adapter_passes_and_two_conflicting_adapters_are_refused_on_audio_cpp_only(tmp_path, monkeypatch):
    caps = _caps_with(tmp_path, monkeypatch, cpp_present=False, audiocpp_present=True)
    caps.check_params(js.GENERATE_FROM_TEXT, {"engine": "yue2", "backbone": STOCK, "adapters": [ADAPTER]})
    with pytest.raises(js.ParamsError) as err:
        caps.check_params(js.GENERATE_FROM_TEXT,
                          {"engine": "yue2", "backbone": STOCK, "adapters": [ADAPTER, ADAPTER_B]})
    assert err.value.field == "adapters" and "audio.cpp" in str(err.value)


@pytest.mark.parametrize("cpp,audiocpp,adapters", [
    (False, True, []),          # no adapter: audio.cpp runs it
    (False, True, None),
    (True, True, [ADAPTER]),    # yue2.cpp has the file: it runs the adapter job
    (True, False, [ADAPTER]),
    (True, False, [ADAPTER, ADAPTER_B]),
])
def test_the_neighbouring_jobs_pass(tmp_path, monkeypatch, cpp, audiocpp, adapters):
    caps = _caps_with(tmp_path, monkeypatch, cpp, audiocpp)
    params = {"engine": "yue2", "backbone": STOCK}
    if adapters is not None:
        params["adapters"] = adapters
    caps.check_params(js.GENERATE_FROM_TEXT, params)


def test_neither_engine_having_the_file_is_still_the_backbone_error(tmp_path, monkeypatch):
    caps = _caps_with(tmp_path, monkeypatch, cpp_present=False, audiocpp_present=False)
    with pytest.raises(js.ParamsError) as err:
        caps.check_params(js.GENERATE_FROM_TEXT, {"engine": "yue2", "backbone": STOCK, "adapters": [ADAPTER]})
    assert err.value.field == "backbone"
