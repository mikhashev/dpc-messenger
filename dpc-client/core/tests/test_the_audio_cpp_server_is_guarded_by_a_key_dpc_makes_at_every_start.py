"""audio.cpp's server answers any local request unless it has an API key (app/server/README.md "API key",
request_guard.h; the fork branch `feat/server-api-key`, ADR-058). DPC starts it with one: a fresh `secrets.token_urlsafe(32)`
at every start, written as the config's top-level `api_key` (never on the command line, which is logged and registered),
sent as `Authorization: Bearer <key>` by every HTTP call of the shared client (`GET /health` needs none), and checked once
after the start: `GET /v1/models` with no key must answer 401; a 200 is a build that ignores the field, which gets one
WARNING per binary while the start carries on. `AudioCppTranscriber` (the Whisper server of an alias) is the same.

The server is `_fake_audiocpp_server.py`, which enforces `api_key` from its config as the real one does (401 without the
bearer, 200 with it, `/health` open; the mode `ignore_api_key` is a build that predates the field). The key is in no log,
error, identity, record or process-registry entry."""

import asyncio
import json
import logging
import re

import httpx
import pytest

from dpc_client_core import process_registry
from dpc_client_core.music import audiocpp as ac
from dpc_client_core.music.audiocpp import ModelRegistration
from tests.test_a_transcription_server_of_its_own_runs_whisper_on_audio_cpp_beside_the_music_server import (  # noqa: F401
    a_voice, ffmpeg, make_transcriber, voice_env, whisper_package,
)
from tests.test_the_audio_cpp_server_is_started_by_dpc_and_unloads_its_model_when_it_lets_go_of_the_card import (
    a_model, fake_env, install_binary, make_engine, starts,
)

KEY_SHAPE = re.compile(r"^[A-Za-z0-9_-]{43}$")          # secrets.token_urlsafe(32): 43 URL-safe characters


def _sep(tmp_path):
    return ModelRegistration("sep", a_model(tmp_path, "mel-band-roformer-f16.gguf"), "mel_band_roformer", "sep")


async def _run_one(engine, tmp_path):
    async with engine.in_use("a test"):
        await engine.start([_sep(tmp_path)])
        return await engine.run_task("sep", {"options": {"x": 1}}, dest=tmp_path / "out" / "mix.wav",
                                     named_dir=tmp_path / "out")


def _everything_said(engine, caplog) -> str:
    """Every place a key could leak to: the log file, the logging records, the process registry, the identity and the
    status details."""
    registry = " ".join(e.command for e in process_registry.get_registry().open_entries())
    return " ".join([engine.tail_log(), caplog.text, registry, json.dumps(engine.identity(), default=str),
                     json.dumps(engine.details(), default=str)])


@pytest.mark.asyncio
async def test_a_start_writes_a_fresh_key_in_the_config_only_and_every_call_carries_it(tmp_path, monkeypatch, caplog):
    rec = tmp_path / "rec"
    fake_env(monkeypatch, rec)
    home = tmp_path / "dpc"
    install_binary(home)
    engine = make_engine(home)
    try:
        with caplog.at_level(logging.DEBUG):
            result = await _run_one(engine, tmp_path)                    # a run succeeds only with the bearer
            assert (await engine.health())["status"] == "ok"
            first = engine._api_key
            [start] = starts(rec)
            assert KEY_SHAPE.match(start["config"]["api_key"]) and start["config"]["api_key"] == first
            assert first not in " ".join(start["argv"])                  # never on the command line
            assert result["audio_file"].endswith("mix.wav")
            assert engine.details()["server_args"]["api_key_enforced"] is True
            seen = _everything_said(engine, caplog)
            assert first not in seen
            # the log's own line of the command names the config, not the key
            assert "DPC starts:" in engine.tail_log() and "--config" in engine.tail_log()
            # a restart makes another key and the calls carry that one
            await engine.stop()
            assert engine._api_key is None and engine.details()["server_args"]["api_key_enforced"] is None
            await _run_one(engine, tmp_path)
            second = engine._api_key
            [one, two] = [s["config"]["api_key"] for s in starts(rec)]
            assert one == first and two == second and first != second and KEY_SHAPE.match(second)
            assert first not in _everything_said(engine, caplog) + json.dumps(starts(rec)[1:], default=str)
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_the_server_refuses_what_carries_no_key_and_the_health_route_stays_open(tmp_path, monkeypatch):
    fake_env(monkeypatch, tmp_path / "rec")
    home = tmp_path / "dpc"
    install_binary(home)
    engine = make_engine(home)
    try:
        async with engine.in_use("a test"):
            await engine.start([_sep(tmp_path)])
            async with httpx.AsyncClient(trust_env=False) as client:
                assert (await client.get(engine.base_url + "/health")).status_code == 200
                bare = await client.get(engine.base_url + "/v1/models")
                assert bare.status_code == 401 and bare.headers["WWW-Authenticate"] == "Bearer"
                wrong = await client.get(engine.base_url + "/v1/models", headers={"Authorization": "Bearer nope"})
                assert wrong.status_code == 401
                ok = await client.get(engine.base_url + "/v1/models",
                                      headers={"Authorization": f"Bearer {engine._api_key}"})
                assert ok.status_code == 200 and [m["id"] for m in ok.json()["data"]] == ["sep"]
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_the_probe_on_an_enforcing_server_passes_silently(tmp_path, monkeypatch, caplog):
    fake_env(monkeypatch, tmp_path / "rec")
    home = tmp_path / "dpc"
    install_binary(home)
    engine = make_engine(home)
    try:
        with caplog.at_level(logging.INFO):
            await _run_one(engine, tmp_path)
        assert engine._api_key_enforced is True
        assert not [r for r in caplog.records if "API key" in r.getMessage() or "enforce" in r.getMessage()]
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_a_build_that_ignores_the_key_logs_one_warning_and_everything_still_works(tmp_path, monkeypatch, caplog):
    rec = tmp_path / "rec"
    fake_env(monkeypatch, rec, "ignore_api_key")
    home = tmp_path / "dpc"
    install_binary(home)
    engine = make_engine(home)
    try:
        with caplog.at_level(logging.WARNING, logger="dpc_client_core.music.audiocpp"):
            await _run_one(engine, tmp_path)                             # the start was not failed, the call went through
            key = engine._api_key
            assert engine._api_key_enforced is False and engine.details()["server_args"]["api_key_enforced"] is False
            warned = [r for r in caplog.records if "does not enforce the API key" in r.getMessage()]
            assert len(warned) == 1 and key not in warned[0].getMessage()
            # a restart of the same binary does not say it again; the neighbour below does for another binary
            await engine.stop()
            await _run_one(engine, tmp_path)
            assert len([r for r in caplog.records if "does not enforce the API key" in r.getMessage()]) == 1
            assert starts(rec)[1]["config"]["api_key"] != key
            assert key not in caplog.text
            engine.config.binary.write_bytes(b"another fake build")     # a new binary: the question is asked again
            await engine.stop()
            await _run_one(engine, tmp_path)
            assert len([r for r in caplog.records if "does not enforce the API key" in r.getMessage()]) == 2
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_a_probe_that_gets_no_answer_does_not_fail_the_start_and_says_unknown(tmp_path, monkeypatch):
    fake_env(monkeypatch, tmp_path / "rec")
    home = tmp_path / "dpc"
    install_binary(home)
    engine = make_engine(home)

    try:
        real = httpx.AsyncClient
        monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **kw: (_ for _ in ()).throw(httpx.ConnectError("no"))
                            if "headers" not in kw and kw.get("timeout") == 5.0 else real(*a, **kw))
        await _run_one(engine, tmp_path)
        assert engine._api_key_enforced is None and engine.details()["server_args"]["api_key_enforced"] is None
    finally:
        await engine.shutdown()


# -- AudioCppTranscriber ------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_whisper_server_of_an_alias_is_guarded_the_same_way(tmp_path, monkeypatch, caplog):
    rec = tmp_path / "rec"
    voice_env(monkeypatch, rec)
    home = tmp_path / "dpc"
    install_binary(home)
    whisper_package(home, monkeypatch)
    engine = make_transcriber(home, "turbo")
    try:
        with caplog.at_level(logging.DEBUG):
            answer = await engine.transcribe(a_voice(tmp_path))
        assert answer["text"]                                            # heard: the call carried the bearer
        key = engine._api_key
        [start] = starts(rec)
        assert KEY_SHAPE.match(start["config"]["api_key"]) and start["config"]["api_key"] == key
        assert key not in " ".join(start["argv"]) and engine.server_config_path.name == "audiocpp_whisper_turbo.json"
        assert engine._api_key_enforced is True
        assert key not in _everything_said(engine, caplog)
        await engine.stop()
        await engine.transcribe(a_voice(tmp_path))
        assert starts(rec)[1]["config"]["api_key"] != key
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_two_servers_of_one_backend_never_share_a_key(tmp_path, monkeypatch):
    rec = tmp_path / "rec"
    voice_env(monkeypatch, rec)
    home = tmp_path / "dpc"
    install_binary(home)
    whisper_package(home, monkeypatch)
    one, two = make_transcriber(home, "turbo"), make_transcriber(home, "other")
    music = make_engine(home)
    try:
        await asyncio.gather(one.transcribe(a_voice(tmp_path)), two.transcribe(a_voice(tmp_path)))
        keys = [s["config"]["api_key"] for s in starts(rec)]
        assert len(keys) == 2 and len(set(keys)) == 2
        assert music._api_key is None                                    # a server that was never started has none
    finally:
        await asyncio.gather(one.shutdown(), two.shutdown(), music.shutdown())


@pytest.mark.asyncio
async def test_a_whisper_server_on_a_build_that_ignores_the_key_warns_once_and_hears(tmp_path, monkeypatch, caplog):
    voice_env(monkeypatch, tmp_path / "rec", "ignore_api_key")
    home = tmp_path / "dpc"
    install_binary(home)
    whisper_package(home, monkeypatch)
    engine = make_transcriber(home, "turbo")
    try:
        with caplog.at_level(logging.WARNING, logger="dpc_client_core.music.audiocpp"):
            assert (await engine.transcribe(a_voice(tmp_path)))["text"]
        assert engine._api_key_enforced is False
        assert len([r for r in caplog.records if "does not enforce the API key" in r.getMessage()]) == 1
    finally:
        await engine.shutdown()
