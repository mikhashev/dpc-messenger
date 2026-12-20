"""Anti's and Zcode's reviews (team chat 1031, 1035), audio.cpp's supervisor:

- the state change to `running` comes after the key probe, so a listener never reads `api_key_enforced: null`;
- any answer to the keyless probe but 401 is a WARNING (once per binary) and `api_key_enforced` False, not `None`
  (which stays "no answer at all");
- the config file holding the key is owner-only where the OS has modes and is removed when the server ends;
- a GPU alias named `x-cpu` has files of its own, apart from `x`'s CPU server's;
- `NOTHING_TO_REGISTER` names the packages a start registers;
- the fake server answers 415 as the real one does: only `application/json` and `*+json`."""

import logging
import os
import stat

import httpx
import pytest

from dpc_client_core.music import audiocpp as ac
from tests._fake_audiocpp_server import is_json_type
from tests.test_the_audio_cpp_server_is_guarded_by_a_key_dpc_makes_at_every_start import _run_one, _sep
from tests.test_the_audio_cpp_server_is_started_by_dpc_and_unloads_its_model_when_it_lets_go_of_the_card import (
    fake_env, install_binary, make_engine,
)


@pytest.mark.asyncio
async def test_a_listener_of_the_running_state_reads_the_probes_answer(tmp_path, monkeypatch):
    fake_env(monkeypatch, tmp_path / "rec")
    home = tmp_path / "dpc"
    install_binary(home)
    engine = make_engine(home)
    seen = []
    engine.on_change = lambda status: seen.append((status.state, engine.details()["server_args"]["api_key_enforced"]))
    try:
        await _run_one(engine, tmp_path)
        running = [enforced for state, enforced in seen if state == "running"]
        assert running == [True], seen
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_a_build_that_ignores_the_key_is_known_to_before_the_running_state_too(tmp_path, monkeypatch):
    fake_env(monkeypatch, tmp_path / "rec", "ignore_api_key")
    home = tmp_path / "dpc"
    install_binary(home)
    engine = make_engine(home)
    seen = []
    engine.on_change = lambda status: seen.append((status.state, engine.details()["server_args"]["api_key_enforced"]))
    try:
        await _run_one(engine, tmp_path)
        assert [enforced for state, enforced in seen if state == "running"] == [False]
    finally:
        await engine.shutdown()


class _Answer:
    def __init__(self, code):
        self.status_code = code


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [403, 404, 500])
async def test_an_answer_that_is_not_401_is_a_warning_and_not_enforced(tmp_path, monkeypatch, caplog, code):
    fake_env(monkeypatch, tmp_path / "rec")
    home = tmp_path / "dpc"
    install_binary(home)
    engine = make_engine(home)
    real_get = httpx.AsyncClient.get

    async def get(self, url, *a, **kw):
        if url.endswith("/v1/models") and "Authorization" not in (self.headers or {}):
            return _Answer(code)
        return await real_get(self, url, *a, **kw)
    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    try:
        with caplog.at_level(logging.WARNING, logger="dpc_client_core.music.audiocpp"):
            await _run_one(engine, tmp_path)
        assert engine._api_key_enforced is False and engine.details()["server_args"]["api_key_enforced"] is False
        warned = [r.getMessage() for r in caplog.records if "does not enforce the API key" in r.getMessage()]
        assert len(warned) == 1 and f"answered {code}" in warned[0] and engine._api_key not in warned[0]
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_the_config_file_holds_the_key_while_the_server_runs_and_is_gone_when_it_ends(tmp_path, monkeypatch):
    fake_env(monkeypatch, tmp_path / "rec")
    home = tmp_path / "dpc"
    install_binary(home)
    engine = make_engine(home)
    try:
        await _run_one(engine, tmp_path)
        path = engine.server_config_path
        assert path.is_file() and engine._api_key in path.read_text(encoding="utf-8")
        if os.name != "nt":
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
        key = engine._api_key
        await engine.stop()
        assert not path.exists(), "the key must not outlive the server that was given it"
        await _run_one(engine, tmp_path)                       # the next start writes its own file with its own key
        assert path.is_file() and key not in path.read_text(encoding="utf-8") and engine._api_key in path.read_text(encoding="utf-8")
    finally:
        await engine.shutdown()
    assert not engine.server_config_path.exists()


@pytest.mark.parametrize("alias, cpu, slug", [
    ("turbo", False, "turbo"), ("turbo", True, "turbo-cpu"), ("turbo@cpu", True, "turbo-cpu"),
    ("big/x", False, "big-x"),
])
def test_the_slug_of_an_ordinary_alias_is_as_it_was(alias, cpu, slug):
    assert ac.transcriber_slug(alias, cpu) == slug


def test_a_gpu_alias_named_like_a_cpu_twin_gets_files_of_its_own():
    twin = ac.transcriber_slug("x", True)
    named = ac.transcriber_slug("x-cpu", False)
    assert twin == "x-cpu" and named != twin and named.startswith("x-cpu-")
    assert ac.transcriber_slug("x-cpu", False) == named                       # stable across calls
    assert ac.transcriber_slug("y-cpu", False) != named                       # and per alias
    assert ac.transcriber_slug("x-cpu@cpu", True) == "x-cpu-cpu" != named


def test_nothing_to_register_names_the_packages_a_start_registers():
    for word in ("Mel-Band RoFormer", "ACE Music", "ACE-Step", "YuE2", "SheetSage2", "Qwen3-ASR", "GigaAM", "ROSVOT",
                 "Music Flamingo"):
        assert word in ac.NOTHING_TO_REGISTER


@pytest.mark.parametrize("content_type, accepted", [
    ("application/json", True), ("Application/JSON; charset=utf-8", True), ("application/vnd.api+json", True),
    ("application/problem+json; x=y", True),
    ("text/plain", False), ("application/x-www-form-urlencoded", False), ("", False),
    ("application/jsonp", False), ("text/json", False), ("multipart/form-data; boundary=json", False),
])
def test_the_fake_servers_415_rule_is_the_real_ones(content_type, accepted):
    assert is_json_type(content_type) is accepted
