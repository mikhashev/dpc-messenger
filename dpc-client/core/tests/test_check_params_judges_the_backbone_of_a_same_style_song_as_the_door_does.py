"""`MusicCapabilities.check_params` names the backbone a YuE2 same-style song continues on and refuses one nothing here
can continue on, with the field `backbone` and the door's own rule (`_same_style_problem`), as it does for a cover
(review of 2026-12-20, Anti and Zcode, team chat 1013-1015). Neighbours: a backbone that can runs; no backbone means
the stock one; a single test probe (no engines) checks nothing; acestep's same-style song is not judged by it."""

import pytest

from dpc_client_core.music import job_schemas as js
from dpc_client_core.music.capabilities import EngineStatus, MusicCapabilities
from tests.test_a_same_style_song_runs_on_audio_cpp_when_the_audio_tokenizer_and_the_backbone_package_are_here import (
    STOCK, V2, _caps_with, _engine_at,
)


def _same(backbone=None, engine="yue2"):
    params = {"engine": engine, "caption": "x"}
    if backbone is not None:
        params["backbone"] = backbone
    return params


@pytest.mark.parametrize("backbone,tokenizer,rs_ftw,field_ok", [
    (V2, True, True, True),          # audio.cpp sings it, with the tokenizer
    (V2, False, True, False),        # no tokenizer: refused on the backbone field
    (V2, True, False, False),        # no RS-FTW package: only audio.cpp could
    (STOCK, True, False, True),      # the 3B package and the tokenizer
    (None, True, False, True),       # no backbone named: the stock one
    (None, False, False, False),     # the stock one, with nothing to continue it on
])
def test_a_same_style_song_names_a_backbone_that_can_continue_or_is_refused_on_that_field(
        tmp_path, monkeypatch, backbone, tokenizer, rs_ftw, field_ok):
    _home, engine = _engine_at(tmp_path, monkeypatch, tokenizer=tokenizer, stock=True, rs_ftw=rs_ftw)
    caps = _caps_with(engine, "absent")
    if field_ok:
        caps.check_params(js.GENERATE_SIMILAR, _same(backbone))
        assert caps.unsupported_reason(js.GENERATE_SIMILAR, _same(backbone)) is None        # the door agrees
        return
    with pytest.raises(js.ParamsError) as raised:
        caps.check_params(js.GENERATE_SIMILAR, _same(backbone))
    assert raised.value.field == "backbone"
    door = caps.unsupported_reason(js.GENERATE_SIMILAR, _same(backbone))
    assert "same-style song on backbone" in raised.value.message
    assert (tokenizer and "RS-FTW" in raised.value.message) or "audio tokenizer" in raised.value.message
    assert raised.value.message.split("cannot run here: ")[1].split("; same style on acestep")[0] in door     # the door's words
    assert caps.unsupported_reason(js.GENERATE_SIMILAR, _same(backbone)) is not None         # the door agrees
    assert tmp_path.name not in raised.value.message and "<user>" not in raised.value.message


def test_a_single_test_probe_and_an_acestep_same_style_song_are_not_judged_here(tmp_path, monkeypatch):
    caps = MusicCapabilities(lambda: EngineStatus(state="stopped", reason="the probe", supervised=True))
    caps.check_params(js.GENERATE_SIMILAR, _same(V2))
    _home, engine = _engine_at(tmp_path, monkeypatch, tokenizer=False, stock=False)
    caps = _caps_with(engine, "absent")
    caps.check_params(js.GENERATE_SIMILAR, _same(V2, engine="acestep"))
