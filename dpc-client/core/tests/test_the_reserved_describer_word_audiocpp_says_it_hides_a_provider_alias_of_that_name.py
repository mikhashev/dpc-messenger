"""Zcode's review (team chat 1035), P3-2: `[music] describe_alias audiocpp` is a reserved word (Music Flamingo on
audio.cpp), so a provider alias literally named `audiocpp` is never the describer. Saving the setting and the report's
`features.describe` say so instead of staying silent. Under `auto` too (Zcode's P3 on 1c43700e): auto picks audio.cpp's
Music Flamingo or the `music_flamingo` alias, so such an alias is reachable under no setting."""

from types import SimpleNamespace

import pytest

from dpc_client_core.music.commands import MusicCommandsMixin
from dpc_client_core.settings import Settings


class _Host(MusicCommandsMixin):
    def __init__(self, home, providers):
        self.settings = Settings(home)
        self.llm_manager = SimpleNamespace(providers=providers)


@pytest.fixture
def home(monkeypatch, tmp_path):
    monkeypatch.setenv("DPC_HOME", str(tmp_path))
    return tmp_path


@pytest.mark.asyncio
@pytest.mark.parametrize("providers, word, warned", [
    ({"audiocpp": object()}, "audiocpp", True),
    ({"AudioCpp": object()}, "audiocpp", True),               # the reserved word is read in any case
    ({"audiocpp": object()}, "AUDIOCPP", True),
    ({"music_flamingo": object()}, "audiocpp", False),        # no alias of that name
    ({"audiocpp": object()}, "auto", True),                   # auto never picks it either
    ({"audiocpp": object()}, " Auto ", True),
    ({"music_flamingo": object()}, "auto", False),            # auto with no alias of that name
    ({"audiocpp": object()}, "music_flamingo", False),        # a named alias: the person chose another describer
    ({"audiocpp": object()}, "none", False),                  # the describer is off
])
async def test_saving_audiocpp_warns_when_a_provider_alias_has_that_name(home, providers, word, warned):
    host = _Host(home, {**providers, "music_flamingo": object()})
    out = await MusicCommandsMixin.save_music_settings(host, config={"describe_alias": word})
    assert out["status"] == "ok", out
    assert bool(out.get("warnings")) is warned
    assert ("Warning:" in out["message"]) is warned
    if warned:
        assert "reserved" in out["warnings"][0] and "audiocpp" in out["warnings"][0].lower()
        assert "not reachable by the describer" in out["warnings"][0]


@pytest.mark.asyncio
@pytest.mark.parametrize("stored, warned", [(None, True), ("audiocpp", True), ("music_flamingo", False)])
async def test_a_save_that_leaves_describe_alias_out_warns_by_the_stored_value(home, stored, warned):
    host = _Host(home, {"audiocpp": object(), "music_flamingo": object()})
    if stored is not None:
        await MusicCommandsMixin.save_music_settings(host, config={"describe_alias": stored})
    out = await MusicCommandsMixin.save_music_settings(host, config={})          # the key left out: the stored one counts
    assert out["status"] == "ok", out
    assert bool(out.get("warnings")) is warned


@pytest.mark.parametrize("word, providers, shadow", [
    ("auto", {"audiocpp": object(), "music_flamingo": object()}, True),
    ("auto", {"music_flamingo": object()}, False),
    ("music_flamingo", {"audiocpp": object(), "music_flamingo": object()}, False),
])
def test_under_auto_the_report_names_the_hidden_alias_whoever_describes(home, monkeypatch, word, providers, shadow):
    host = _Host(home, {name: SimpleNamespace(supports_audio=lambda: True) for name in providers})
    monkeypatch.setattr(host, "_music_config_value", lambda key, default=None: word)
    monkeypatch.setattr(host, "_music_describe_audiocpp_problem", lambda: "no package")   # auto falls to the alias
    status = host._music_describer_status()
    assert status["status"] == "supported" and status["alias"] == "music_flamingo"
    assert ("reserved" in status["reason"]) is shadow


@pytest.mark.parametrize("providers, shadow", [({"audiocpp": object()}, True), ({}, False)])
def test_the_report_reason_names_the_hidden_alias(home, monkeypatch, providers, shadow):
    host = _Host(home, providers)
    monkeypatch.setattr(host, "_music_config_value", lambda key, default=None: "audiocpp")
    monkeypatch.setattr(host, "_music_describe_audiocpp_problem", lambda: None)
    status = host._music_describer_status()
    assert status["status"] == "supported" and status["runs_on"] == "audio.cpp"
    assert ("reserved" in status["reason"]) is shadow
    # the same note when audio.cpp cannot run it: a person who named a provider that way must still read why
    monkeypatch.setattr(host, "_music_describe_audiocpp_problem", lambda: "no package")
    refused = host._music_describer_status()
    assert refused["status"] == "unsupported" and ("reserved" in refused["reason"]) is shadow
