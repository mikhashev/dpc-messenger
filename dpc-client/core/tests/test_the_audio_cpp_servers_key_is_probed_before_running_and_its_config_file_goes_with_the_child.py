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


# -- Anti's and Zcode's review of 506aed3f: a start that never had a child leaves no key behind -----------------------


import asyncio  # noqa: E402

from dpc_client_core.music.engine_base import MusicEngineError  # noqa: E402


def _fails_at(engine, monkeypatch, where, exc):
    seen = {}

    def open_log(cmd):
        seen["config"] = engine.server_config_path.is_file()       # the key file is there when the start goes on
        if where == "log":
            raise exc
        return real_open_log(cmd)

    async def spawn(cmd):
        seen["config"] = engine.server_config_path.is_file()
        raise exc
    real_open_log = engine._open_log
    monkeypatch.setattr(engine, "_open_log", open_log)
    if where == "spawn":
        monkeypatch.setattr(engine, "_spawn", spawn)
    return seen


@pytest.mark.asyncio
@pytest.mark.parametrize("where, exc", [
    ("log", OSError("the log folder is read-only")), ("log", RuntimeError("anything else")),
    ("spawn", OSError("no such binary")), ("spawn", asyncio.CancelledError()),
])
async def test_a_start_that_fails_before_its_child_removes_the_key_file(tmp_path, monkeypatch, where, exc):
    fake_env(monkeypatch, tmp_path / "rec")
    home = tmp_path / "dpc"
    install_binary(home)
    engine = make_engine(home)
    seen = _fails_at(engine, monkeypatch, where, exc)
    try:
        with pytest.raises((MusicEngineError, RuntimeError, OSError, asyncio.CancelledError)):
            async with engine.in_use("a test"):
                await engine.start([_sep(tmp_path)])
        assert seen["config"] is True
        assert not engine.server_config_path.exists() and engine._api_key is None
        # a stop with no child afterwards changes nothing, and the next start works and writes its own
        monkeypatch.undo()
        fake_env(monkeypatch, tmp_path / "rec")
        await engine.stop()
        await _run_one(engine, tmp_path)
        assert engine._api_key in engine.server_config_path.read_text(encoding="utf-8")
    finally:
        await engine.shutdown()
    assert not engine.server_config_path.exists()


@pytest.mark.asyncio
async def test_a_temp_file_of_the_config_a_hard_kill_left_is_swept_at_the_start(tmp_path, monkeypatch):
    fake_env(monkeypatch, tmp_path / "rec")
    home = tmp_path / "dpc"
    install_binary(home)
    engine = make_engine(home)
    folder = engine.server_config_path.parent
    folder.mkdir(parents=True, exist_ok=True)
    left = folder / f".{engine.server_config_path.name}-abc123.tmp"
    left.write_text('{"api_key": "old"}', encoding="utf-8")
    other = folder / ".another_file.json-abc123.tmp"                 # not ours: left alone
    other.write_text("x", encoding="utf-8")
    try:
        await _run_one(engine, tmp_path)
        assert not left.exists() and other.exists()
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("answers, enforced, warned", [
    ([503, 401], True, False),                      # a one-off server error, then the key's 401: no warning
    ([500, 200], False, True),                      # then an answer without the key: the warning
    ([404], False, True),                           # not a server error: not asked again
])
async def test_a_server_error_to_the_key_probe_is_asked_once_more(tmp_path, monkeypatch, caplog, answers, enforced,
                                                                    warned):
    fake_env(monkeypatch, tmp_path / "rec")
    monkeypatch.setattr(ac, "KEY_PROBE_RETRY_S", 0.0)
    home = tmp_path / "dpc"
    install_binary(home)
    engine = make_engine(home)
    real_get = httpx.AsyncClient.get
    left = list(answers)
    asked = []

    async def get(self, url, *a, **kw):
        if url.endswith("/v1/models") and "Authorization" not in (self.headers or {}):
            asked.append(url)
            return _Answer(left.pop(0))
        return await real_get(self, url, *a, **kw)
    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    try:
        with caplog.at_level(logging.WARNING, logger="dpc_client_core.music.audiocpp"):
            await _run_one(engine, tmp_path)
        assert engine._api_key_enforced is enforced and len(asked) == len(answers)
        assert any("does not enforce the API key" in r.getMessage() for r in caplog.records) is warned
    finally:
        await engine.shutdown()
