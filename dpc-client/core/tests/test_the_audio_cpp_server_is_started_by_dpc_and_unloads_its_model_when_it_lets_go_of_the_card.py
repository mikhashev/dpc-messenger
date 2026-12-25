"""ADR-058, slice 1 of DPC-CANNOT-INSTALL-START-OR-STOP-AUDIO-CPP-AS-AN-ENGINE: DPC supervises one
`audiocpp_server` like its other music engines, and the model it loads leaves the card with the lease.

The server runs with model management off: its models are registered in the config DPC writes (what the
start asks for, plus every package present), each loading at its first `POST /v1/tasks/run`; a start that
asks for a registration the running server lacks restarts it once. The server holds a loaded model until
told to unload (`idle_unload_ms` 0), so a yield posts `unload_all_models` and stops the server, and every
stop posts it first; a server that will not unload is stopped. A call is `POST /v1/tasks/run` or
`POST /v1/tasks/unload_all_models`; an error answer is `MusicEngineError`. Input audio goes through ffmpeg to the model's rate first. The
server is `_fake_audiocpp_server.py`, a real child process, so the process handling runs on Windows and
on Linux CI alike; ffmpeg is a recorded stand-in.
"""

import asyncio
import base64
import json
import logging
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from dpc_client_core import process_registry
from dpc_client_core.managers import audiocpp_fetcher
from dpc_client_core.managers.local_engine_pin_fetcher import marker_path
from dpc_client_core.music import audiocpp
from dpc_client_core.music.audiocpp import (
    BINARY_NAME, DEFAULT_PORT, LOOPBACK, MAX_LOADED_MODELS, AudioCppServer, ModelRegistration, decode_to_wav,
    read_config,
)
from dpc_client_core.music.capabilities import MusicCapabilities
from dpc_client_core.music.commands import MusicCommandsMixin
from dpc_client_core.music.engine_base import MusicEngineError
from dpc_client_core.music.identity import MediaTools
from dpc_client_core.settings import Settings

FAKE_SERVER = Path(__file__).with_name("_fake_audiocpp_server.py")


class FakeAudioCppServer(AudioCppServer):
    """The real supervisor, launching the fake server script with the real flags."""

    def build_command(self, port):
        cmd = super().build_command(port)
        return [sys.executable, str(FAKE_SERVER), *cmd[1:]]


def install_binary(home: Path) -> Path:
    """A stand-in for DPC's pinned build, with the marker its download writes."""
    exe = audiocpp.default_binary(home)
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_bytes(b"fake audiocpp_server")
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    marker_path(exe.parent).write_text(json.dumps({"tag": exe.parent.parent.name, "platform": exe.parent.name}),
                                       encoding="utf-8")
    return exe


def make_engine(home: Path, settings=None, **kw) -> FakeAudioCppServer:
    values = {"audiocpp_port": "0", **(settings or {})}

    def config():
        return read_config(lambda s, k, f=None: values.get(k, f), home)
    return FakeAudioCppServer(config(), dpc_home=home, config_source=config, **kw)


def fake_env(monkeypatch, record: Path, modes: str = ""):
    monkeypatch.setenv("FAKE_AUDIOCPP_MODE", modes)
    monkeypatch.setenv("FAKE_AUDIOCPP_RECORD", str(record))


def routes(record: Path):
    return [p.stem.split("-", 1)[1] for p in sorted(record.glob("[0-9][0-9][0-9]-*.json")) if not p.stem.startswith("000")]


def a_model(tmp_path: Path, name="whisper-large-v3-turbo-q8_0.gguf") -> Path:
    path = tmp_path / "packages" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"GGUF")
    return path


def whisper(tmp_path: Path) -> ModelRegistration:
    return ModelRegistration("whisper", a_model(tmp_path), "crisperwhisper", "asr")


def a_package(home: Path, package: Path = audiocpp.MEL_BAND_ROFORMER_PACKAGE, data: bytes = b"GGUF") -> Path:
    """A model package in the default models folder (a start by hand needs one)."""
    path = audiocpp.default_models_dir(home) / package
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def pin_stand_in(monkeypatch, path: Path, family: str, precision: str, backbone=None) -> None:
    """Pin the stand-in package at `path` as the file of `family` (and YuE2 `backbone`) at `precision`, so a job's
    sha256 check (`AudioCppServer.package_pin_problem`) passes on it."""
    import dataclasses
    import hashlib
    from dpc_client_core.managers import music_model_fetcher as mmf
    models = mmf.for_package(family, backbone)
    data = path.read_bytes()
    monkeypatch.setitem(models.PRECISIONS, precision, dataclasses.replace(
        models.PRECISIONS[precision], sha256=hashlib.sha256(data).hexdigest(), size=len(data)))


def starts(record: Path):
    """Every start of the fake server: `{"argv", "config"}`, oldest first."""
    log = record / "starts.jsonl"
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.is_file() else []


# -- settings --------------------------------------------------------------------------


def test_the_settings_have_defaults_and_a_bad_value_falls_back(tmp_path):
    home = tmp_path / "dpc"
    config = read_config(lambda s, k, f=None: f, home)
    assert config.binary == audiocpp_fetcher.install_root(home) / BINARY_NAME
    assert config.default_binary is None  # the default is no override
    assert config.port == DEFAULT_PORT == 9993 and config.idle_stop_s == 300.0
    assert config.models_dir == home / "models" / "audio-cpp"
    assert config.log_path == home / "logs" / "audiocpp-server.log"

    bad = {"audiocpp_port": "70000", "audiocpp_idle_stop_s": "-5", "audiocpp_binary": str(tmp_path / "b" / "srv")}
    config = read_config(lambda s, k, f=None: bad.get(k, f), home)
    assert config.port == 9993 and config.idle_stop_s == 300.0
    assert config.binary == tmp_path / "b" / "srv" and config.default_binary == audiocpp.default_binary(home)
    # Port 0 is a free port at each start, not a bad value.
    assert read_config(lambda s, k, f=None: {"audiocpp_port": "0"}.get(k, f), home).port == 0


def test_a_fresh_config_ini_writes_the_keys_and_the_form_saves_and_refuses_them(tmp_path, monkeypatch):
    monkeypatch.setenv("DPC_HOME", str(tmp_path))
    settings = Settings(tmp_path)
    text = (tmp_path / "config.ini").read_text(encoding="utf-8")
    for key in ("audiocpp_binary", "audiocpp_port", "audiocpp_idle_stop_s"):
        assert f"{key} = " in text, key
    form = settings.get_music_settings()
    assert form["audiocpp_binary"] == "" and form["audiocpp_port"] == 9993 and form["audiocpp_idle_stop_s"] == 300.0

    settings.set_music_settings(audiocpp_binary=str(tmp_path / "build" / "srv"), audiocpp_port=18180,
                                audiocpp_idle_stop_s=60)
    again = Settings(tmp_path).get_music_settings()
    assert again["audiocpp_port"] == 18180 and again["audiocpp_idle_stop_s"] == 60.0
    assert again["audiocpp_binary"] == str(tmp_path / "build" / "srv")
    config = read_config(Settings(tmp_path).get, tmp_path)
    assert config.port == 18180 and config.binary == tmp_path / "build" / "srv"
    with pytest.raises(ValueError, match="music.audiocpp_port"):
        settings.set_music_settings(audiocpp_port=65536)
    with pytest.raises(ValueError, match="music.audiocpp_idle_stop_s"):
        settings.set_music_settings(audiocpp_idle_stop_s=-1)
    settings.set_music_settings(audiocpp_port=0)  # the neighbour: a free port at each start
    assert Settings(tmp_path).get_music_settings()["audiocpp_port"] == 0


def test_a_binary_other_than_the_default_is_logged_once_as_an_override(tmp_path, caplog):
    home = tmp_path / "dpc"
    local = tmp_path / "builds" / "dpc-local-0000" / BINARY_NAME
    engine = AudioCppServer(read_config(lambda s, k, f=None: {"audiocpp_binary": str(local)}.get(k, f), home),
                            dpc_home=home)
    with caplog.at_level(logging.INFO, logger="dpc_client_core.music.audiocpp"):
        engine.build_command(9993)
        engine.build_command(9993)
    lines = [r.getMessage() for r in caplog.records if "overrides the default" in r.getMessage()]
    assert len(lines) == 1 and str(local) in lines[0] and audiocpp.RELEASE_TAG in lines[0]

    caplog.clear()
    for value in ("", str(audiocpp.default_binary(home))):  # empty, and the default path written out
        plain = AudioCppServer(read_config(lambda s, k, f=None, v=value: {"audiocpp_binary": v}.get(k, f), home),
                               dpc_home=home)
        with caplog.at_level(logging.INFO, logger="dpc_client_core.music.audiocpp"):
            plain.build_command(9993)
    assert not [r for r in caplog.records if "overrides the default" in r.getMessage()]


def test_the_command_binds_loopback_with_one_resident_model_and_no_model_management(tmp_path):
    home = tmp_path / "dpc"
    a_package(home)
    engine = AudioCppServer(read_config(lambda s, k, f=None: f, home), dpc_home=home)
    cmd = engine.build_command(9993)
    assert cmd[cmd.index("--host") + 1] == LOOPBACK and cmd[cmd.index("--port") + 1] == "9993"
    assert cmd[cmd.index("--max-loaded-models") + 1] == str(MAX_LOADED_MODELS) == "1"
    assert cmd[cmd.index("--idle-unload-ms") + 1] == "0"
    assert "--ui-management" not in cmd and "--models-root" not in cmd
    written = json.loads(Path(cmd[cmd.index("--config") + 1]).read_text(encoding="utf-8"))
    assert written["host"] == LOOPBACK and written["port"] == 9993
    assert written["lazy_load"] is True and written["max_loaded_models"] == 1 and written["idle_unload_ms"] == 0
    assert written["ui"] is False and written["ui_management"] is False and "models_root" not in written
    assert "0.0.0.0" not in cmd and "0.0.0.0" not in json.dumps(written)


def _written_models(engine: AudioCppServer):
    cmd = engine.build_command(9993)
    return json.loads(Path(cmd[cmd.index("--config") + 1]).read_text(encoding="utf-8"))["models"]


def test_the_config_registers_each_package_present_at_its_chosen_precision(tmp_path):
    home = tmp_path / "dpc"
    values = {}
    engine = AudioCppServer(read_config(lambda s, k, f=None: values.get(k, f), home), dpc_home=home)
    assert _written_models(engine) == []  # nothing present: nothing to register
    mel = a_package(home)
    assert _written_models(engine) == [{"id": "mel_band_roformer", "family": "mel_band_roformer", "path": str(mel),
                                        "task": "sep", "mode": "offline", "lazy": True}]
    # ACE Music present at Q8_0 while F16 is chosen: not registered (DPC never runs a precision not chosen).
    a_package(home, audiocpp.ACE_MUSIC_PRECISIONS["q8_0"].package)
    values["audiocpp_ace_music_precision"] = "f16"
    engine = AudioCppServer(read_config(lambda s, k, f=None: values.get(k, f), home), dpc_home=home)
    assert [m["id"] for m in _written_models(engine)] == ["mel_band_roformer"]
    f16 = a_package(home, audiocpp.ACE_MUSIC_PRECISIONS["f16"].package)
    models = {m["id"]: m for m in _written_models(engine)}
    assert set(models) == {"mel_band_roformer", "ace_music"}
    assert models["ace_music"] == {"id": "ace_music", "family": "ace_music", "path": str(f16), "task": "gen",
                                   "mode": "offline", "lazy": True}
    assert set(engine.status_models()) == set()  # registered, not loaded
    assert all(Path(m["path"]).is_absolute() for m in models.values())


def test_a_missing_binary_is_not_installed_and_named(tmp_path):
    home = tmp_path / "dpc"
    status = make_engine(home).status()
    assert status.state == "not_installed" and "the person downloads the audio.cpp server" in status.reason
    assert "Download button in the Music Player's engine settings" in status.reason and tmp_path.name not in status.reason  # the reason reaches peers
    # The neighbour: a binary named by the setting, missing, names the setting and no path either.
    other = make_engine(home, {"audiocpp_binary": str(tmp_path / "builds" / BINARY_NAME)}).status()
    assert other.state == "not_installed" and "[music] audiocpp_binary" in other.reason
    assert tmp_path.name not in other.reason and "native model manager" not in other.reason
    install_binary(home)
    status = make_engine(home).status()
    assert status.state == "stopped" and status.available and status.key == "audiocpp"


# -- the child -------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_start_reaches_a_healthy_server_once_and_stop_ends_it(tmp_path, monkeypatch):
    fake_env(monkeypatch, tmp_path / "rec")
    home = tmp_path / "dpc"
    install_binary(home)
    a_package(home)
    engine = make_engine(home)
    try:
        await asyncio.gather(engine.start(), engine.start())
        assert engine.status().state == "running", engine.status().reason
        assert engine.version == "0.0.0-fake (fake0000)"
        assert len(starts(tmp_path / "rec")) == 1
        pid = engine.details()["pid"]
        entries = [e for e in process_registry.get_registry().open_entries() if e.launcher == "audiocpp_server"]
        assert [e.pid for e in entries] == [pid]
        health = await engine.health()
        assert health["status"] == "ok" and health["ui_management"] is False and health["models"] == 1
        assert engine.card_lease.alias == "music:audiocpp" and engine.card_lease.granted
        proc = engine._proc
        assert await engine.stop() is True
        assert proc.returncode is not None and engine.status().state == "stopped"
        assert not engine.card_lease.granted
        assert not [e for e in process_registry.get_registry().open_entries() if e.launcher == "audiocpp_server"]
        if sys.platform != "win32":
            assert proc.returncode == 0 and "graceful stop" in engine.tail_log()
        assert "unload_all_models" not in " ".join(routes(tmp_path / "rec"))  # nothing was loaded
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,says", [("", False), ("ui_management_on", True)],
                         ids=["health says ui_management false", "health says true"])
async def test_a_server_starts_whatever_its_health_says_of_model_management(tmp_path, monkeypatch, caplog, mode, says):
    import httpx
    fake_env(monkeypatch, tmp_path / "rec", mode)
    home = tmp_path / "dpc"
    install_binary(home)
    a_package(home)
    engine = make_engine(home)
    try:
        with caplog.at_level(logging.WARNING, logger="dpc_client_core.music.audiocpp"):
            await engine.start()
        assert engine.status().state == "running", engine.status().reason
        assert (await engine.health())["ui_management"] is says
        assert any("ui_management is on" in r.getMessage() for r in caplog.records) is says
        # Under the config DPC writes, a load by path is refused.
        # (with the server's API key, as DPC's own calls carry it: without one this would be a 401)
        async with httpx.AsyncClient(trust_env=False, headers={"Authorization": f"Bearer {engine._api_key}"}) as client:
            resp = await client.post(engine.base_url + "/v1/models/load",
                                     json={"id": "x", "path": str(a_model(tmp_path)), "family": "f", "task": "asr"})
        assert resp.status_code == 403
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_a_start_with_no_package_to_register_is_refused_and_says_why(tmp_path, monkeypatch):
    rec = tmp_path / "rec"
    fake_env(monkeypatch, rec)
    home = tmp_path / "dpc"
    install_binary(home)
    # The chosen precision's file is what counts: Q8_0 Mel-Band present while F16 is chosen is nothing to run.
    a_package(home, audiocpp.MEL_BAND_ROFORMER_PRECISIONS["q8_0"].package)
    engine = make_engine(home)
    try:
        with pytest.raises(MusicEngineError) as err:
            await engine.start()
        assert err.value.code == "not_installed" and "no model package" in err.value.message
        assert str(tmp_path) not in err.value.message and tmp_path.name not in err.value.message
        assert not engine.alive() and not engine.card_lease.granted and starts(rec) == []
        assert engine.status().state == "stopped"  # the engine is installed; a package is what is missing
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_a_start_by_hand_registers_every_package_present(tmp_path, monkeypatch):
    rec = tmp_path / "rec"
    fake_env(monkeypatch, rec)
    home = tmp_path / "dpc"
    install_binary(home)
    mel = a_package(home)
    ace = a_package(home, audiocpp.ACE_MUSIC_PACKAGE)
    engine = make_engine(home)
    try:
        await engine.start()
        [start] = starts(rec)
        assert start["config"]["ui_management"] is False
        assert {m["id"]: m["path"] for m in start["config"]["models"]} == {
            "mel_band_roformer": str(mel), "ace_music": str(ace)}
        assert all(m["lazy"] is True for m in start["config"]["models"])
        assert engine.status().models == {}  # registered, nothing loaded yet
        async with engine.in_use("a test"):
            await engine.start([engine.mel_band_roformer_registration()])  # registered already: no restart
        assert len(starts(rec)) == 1
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_a_job_whose_package_the_running_server_lacks_restarts_it_once(tmp_path, monkeypatch):
    rec = tmp_path / "rec"
    fake_env(monkeypatch, rec, "ace_music")
    home = tmp_path / "dpc"
    install_binary(home)
    a_package(home)
    values = {"audiocpp_port": "0"}

    def config():
        return read_config(lambda s, k, f=None: values.get(k, f), home)
    engine = FakeAudioCppServer(config(), dpc_home=home, config_source=config)
    try:
        await engine.start()  # by hand: Mel-Band only, ACE Music not downloaded yet
        assert [m["id"] for m in starts(rec)[-1]["config"]["models"]] == ["mel_band_roformer"]
        # ACE Music downloaded while the server ran: the job asking for it restarts it, keeping the card.
        q8 = a_package(home, audiocpp.ACE_MUSIC_PACKAGE)
        async with engine.in_use("a job"):
            await engine.start([engine.ace_music_registration()])
            assert engine.card_lease.granted
            await engine.run_task("ace_music", {"text": "piano", "duration_sec": 1})
        assert len(starts(rec)) == 2
        assert {m["id"]: m["path"] for m in starts(rec)[-1]["config"]["models"]} == {
            "ace_music": str(q8), "mel_band_roformer": str(audiocpp.default_models_dir(home)
                                                           / audiocpp.MEL_BAND_ROFORMER_PACKAGE)}
        # The model it held is unloaded before the swap's stop; the second job with the same package keeps it.
        async with engine.in_use("a second job"):
            await engine.start([engine.ace_music_registration()])
            await engine.run_task("ace_music", {"text": "piano", "duration_sec": 1})
        assert len(starts(rec)) == 2
        # The neighbour: another precision chosen while it runs restarts it once more, at that precision.
        f16 = a_package(home, audiocpp.ACE_MUSIC_PRECISIONS["f16"].package)
        values["audiocpp_ace_music_precision"] = "f16"
        async with engine.in_use("a third job"):
            await engine.start([engine.ace_music_registration(engine.ace_music_precision())])
        assert len(starts(rec)) == 3
        assert "tasks-unload_all_models" in routes(rec)  # the swap unloaded the loaded model first
        assert {m["id"]: m["path"] for m in starts(rec)[-1]["config"]["models"]}["ace_music"] == str(f16)
        assert engine.alive() and engine.card_lease.granted
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_a_registration_whose_package_is_missing_is_refused_before_any_child(tmp_path, monkeypatch):
    rec = tmp_path / "rec"
    fake_env(monkeypatch, rec)
    home = tmp_path / "dpc"
    install_binary(home)
    engine = make_engine(home)
    try:
        with pytest.raises(MusicEngineError) as err:
            await engine.start([ModelRegistration("ace_music", tmp_path / "gone.gguf", "ace_music", "gen")])
        assert err.value.code == "not_installed" and "gone.gguf" in err.value.message
        with pytest.raises(MusicEngineError) as err:
            await engine.start([ModelRegistration("", a_model(tmp_path), "ace_music", "gen")])
        assert err.value.code == "invalid_params"
        assert starts(rec) == [] and not engine.card_lease.granted
    finally:
        await engine.shutdown()


# -- letting go of the card unloads the model --------------------------------------------


@pytest.mark.asyncio
async def test_a_stop_unloads_the_loaded_model_before_the_child_goes(tmp_path, monkeypatch):
    rec = tmp_path / "rec"
    fake_env(monkeypatch, rec)
    home = tmp_path / "dpc"
    install_binary(home)
    engine = make_engine(home)
    try:
        async with engine.in_use("a test"):
            await engine.start([whisper(tmp_path)])
            assert engine.status().models == {}  # registered: it loads at its first run
            await engine.run_task("whisper", {"language": "en"})
            assert engine.status().models == {"whisper": "whisper-large-v3-turbo-q8_0.gguf"}
        assert engine.card_lease.granted  # warm: the model stays with the grant until it is let go
        assert await engine.stop("ui_stop") is True
        assert routes(rec) == ["tasks-run", "tasks-unload_all_models"]
        assert not engine.card_lease.granted and not engine.alive() and engine.status().models == {}
        [start] = starts(rec)
        assert start["config"]["models"] == [{"id": "whisper", "family": "crisperwhisper", "path": str(a_model(tmp_path)),
                                              "task": "asr", "mode": "offline", "lazy": True}]
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_a_yield_unloads_the_model_and_stops_the_server_so_the_card_is_free(tmp_path, monkeypatch):
    rec = tmp_path / "rec"
    fake_env(monkeypatch, rec)
    home = tmp_path / "dpc"
    install_binary(home)
    engine = make_engine(home)
    try:
        async with engine.in_use("a test"):
            await engine.start([whisper(tmp_path)])
            await engine.run_task("whisper", {"language": "en"})
        assert await engine.card_lease.give_up_for("a contender") == "let_go"
        assert routes(rec)[-1] == "tasks-unload_all_models"  # the model goes first, then the process
        assert not engine.card_lease.granted and not engine.alive()
        # The next use starts the server again, and its first run loads again.
        async with engine.in_use("a second test"):
            await engine.start([whisper(tmp_path)])
            result = await engine.run_task("whisper", {"language": "en"})
        assert result["text"] == "hello from the fake" and engine.alive()
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_a_yield_with_nothing_loaded_still_stops_the_server_without_an_unload(tmp_path, monkeypatch):
    rec = tmp_path / "rec"
    fake_env(monkeypatch, rec)
    home = tmp_path / "dpc"
    install_binary(home)
    a_package(home)
    engine = make_engine(home)
    try:
        await engine.start()  # a start by hand: granted, nothing loaded
        assert engine.card_lease.granted
        assert await engine.card_lease.give_up_for("a contender") == "let_go"
        assert not engine.card_lease.granted and not engine.alive()
        assert routes(rec) == []  # nothing was loaded, so no unload call
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_a_yield_of_a_stopped_server_has_nothing_to_give(tmp_path, monkeypatch):
    rec = tmp_path / "rec"
    fake_env(monkeypatch, rec)
    home = tmp_path / "dpc"
    install_binary(home)
    engine = make_engine(home)
    try:
        assert await engine._yield_card("a contender") == "nothing_to_give"
        assert routes(rec) == []
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_a_busy_engine_refuses_to_yield_and_unloads_nothing(tmp_path, monkeypatch):
    rec = tmp_path / "rec"
    fake_env(monkeypatch, rec)
    home = tmp_path / "dpc"
    install_binary(home)
    engine = make_engine(home)
    try:
        async with engine.in_use("a running job"):
            await engine.start([whisper(tmp_path)])
            assert await engine._yield_card("a contender") == "refused"
        assert routes(rec) == []
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_a_server_that_will_not_unload_is_stopped_so_the_card_is_free(tmp_path, monkeypatch):
    rec = tmp_path / "rec"
    fake_env(monkeypatch, rec, "unload_fails")
    home = tmp_path / "dpc"
    install_binary(home)
    engine = make_engine(home)
    try:
        async with engine.in_use("a test"):
            await engine.start([whisper(tmp_path)])
            await engine.run_task("whisper", {"language": "en"})
        assert await engine.card_lease.give_up_for("a contender") == "let_go"
        assert not engine.alive() and not engine.card_lease.granted
    finally:
        await engine.shutdown()


# -- running a task --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_task_runs_and_writes_its_audio_and_named_outputs_to_files(tmp_path, monkeypatch):
    rec = tmp_path / "rec"
    fake_env(monkeypatch, rec)
    home = tmp_path / "dpc"
    install_binary(home)
    engine = make_engine(home)
    try:
        async with engine.in_use("a test"):
            await engine.start([ModelRegistration("sep", a_model(tmp_path, "mel-band-roformer-f16.gguf"),
                                                  "mel_band_roformer", "sep")])
            out = tmp_path / "out"
            result = await engine.run_task("sep", {"options": {"x": 1}}, dest=out / "mix.wav", named_dir=out)
        assert "audio" not in result and result["audio_file"] == str(out / "mix.wav")
        assert (out / "mix.wav").read_bytes()[:4] == b"RIFF"
        named = {i["id"]: i for i in result["named_audio_outputs"]}
        assert set(named) == {"vocals", "instrumental"} and "audio" not in named["vocals"]
        assert (out / "vocals.wav").read_bytes()[:4] == b"RIFF" and (out / "instrumental.wav").is_file()
        assert result["artifacts"][0]["kind"] == "custom"  # artifacts come back as sent
        run = json.loads(next(rec.glob("*-tasks-run.json")).read_text(encoding="utf-8"))
        assert run == {"model": "sep", "request": {"options": {"x": 1}}}
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,code", [("fail_run", "engine_refused"), ("busy_run", "engine_busy")])
async def test_an_error_answer_is_a_music_engine_error_with_the_servers_message(tmp_path, monkeypatch, mode, code):
    fake_env(monkeypatch, tmp_path / "rec", mode)
    home = tmp_path / "dpc"
    install_binary(home)
    engine = make_engine(home)
    try:
        async with engine.in_use("a test"):
            await engine.start([whisper(tmp_path)])
            with pytest.raises(MusicEngineError) as err:
                await engine.run_task("whisper", {"language": "en"})
        assert err.value.code == code
        assert "POST /v1/tasks/run answered" in err.value.message
        assert ("does not match" if mode == "fail_run" else "model is busy") in err.value.message
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_a_failed_run_still_shows_the_model_it_loaded(tmp_path, monkeypatch):
    fake_env(monkeypatch, tmp_path / "rec", "fail_run")
    home = tmp_path / "dpc"
    install_binary(home)
    engine = make_engine(home)
    try:
        async with engine.in_use("a test"):
            await engine.start([whisper(tmp_path)])
            assert await engine.unload_all_models() == []  # registered, never loaded
            assert engine.status().models == {}
            with pytest.raises(MusicEngineError):
                await engine.run_task("whisper", {"language": "en"})
            # The run loaded the model lazily before it failed: the server holds it.
            assert list(engine.status().models) == ["whisper"]
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_a_task_on_a_stopped_engine_is_unreachable_not_a_crash(tmp_path):
    engine = make_engine(tmp_path / "dpc")
    with pytest.raises(MusicEngineError) as err:
        await engine.run_task("whisper", {"language": "en"})
    assert err.value.code == "not_running"


@pytest.mark.asyncio
@pytest.mark.parametrize("given", [None, 900.0], ids=["the upload's timeout", "a timeout the caller gives"])
async def test_the_run_that_loads_the_model_waits_its_load_time_too_and_the_next_does_not(tmp_path, given):
    from dpc_client_core.music.engine_base import upload_timeout_s
    engine = make_engine(tmp_path / "dpc")
    package = a_model(tmp_path)
    package.write_bytes(b"\0" * (3 * 1024 * 1024))
    engine._registered = {"whisper": ModelRegistration("whisper", package, "crisperwhisper", "asr")}
    waited = []

    async def post(path, body, timeout_s):
        waited.append(timeout_s)
        return {"text": "ok"}
    engine._post_json = post
    body_size = len(json.dumps({"model": "whisper", "request": {}}))
    base = given if given is not None else upload_timeout_s(body_size)
    await engine.run_task("whisper", {}, timeout_s=given)
    await engine.run_task("whisper", {}, timeout_s=given)
    assert waited == [base + upload_timeout_s(3 * 1024 * 1024), base]
    # An id the server did not register adds nothing (the server refuses it at once).
    await engine.run_task("other", {}, timeout_s=given)
    assert waited[-1] == (given if given is not None else upload_timeout_s(len(json.dumps({"model": "other",
                                                                                          "request": {}}))))


# -- input audio through ffmpeg ------------------------------------------------------------


class RecordedFfmpeg:
    def __init__(self, rc=0):
        self.calls, self.rc = [], rc

    def __call__(self, cmd, *, timeout):
        self.calls.append(list(cmd))
        if self.rc == 0:
            Path(cmd[-1]).write_bytes(b"RIFF....WAVE")
        return subprocess.CompletedProcess(cmd, self.rc, b"", b"bad input")


@pytest.mark.parametrize("rate,channels", [(16000, 1), (44100, 2)])
def test_the_input_is_converted_at_the_rate_and_channels_asked(tmp_path, rate, channels):
    ffmpeg = RecordedFfmpeg()
    tools = MediaTools(ffmpeg="ffmpeg", ffprobe=None, runner=ffmpeg)
    decode_to_wav(tmp_path / "in.mp3", tmp_path / "out.wav", rate=rate, channels=channels, tools=tools)
    cmd = ffmpeg.calls[0]
    assert cmd[cmd.index("-ar") + 1] == str(rate) and cmd[cmd.index("-ac") + 1] == str(channels)
    assert cmd[cmd.index("-f") + 1] == "wav" and cmd[cmd.index("-c:a") + 1] == "pcm_s16le"
    assert cmd[-1] == str(tmp_path / "out.wav")


def test_a_conversion_without_ffmpeg_a_bad_rate_or_a_failed_ffmpeg_says_so(tmp_path):
    with pytest.raises(MusicEngineError) as err:
        decode_to_wav(tmp_path / "a", tmp_path / "b.wav", rate=16000, channels=1, tools=MediaTools())
    assert err.value.code == "not_installed" and "ffmpeg" in err.value.message
    tools = MediaTools(ffmpeg="ffmpeg", runner=RecordedFfmpeg())
    for rate in (0, -1, 16000.0, True):
        with pytest.raises(MusicEngineError) as err:
            decode_to_wav(tmp_path / "a", tmp_path / "b.wav", rate=rate, channels=1, tools=tools)
        assert err.value.code == "invalid_params"
    with pytest.raises(MusicEngineError) as err:
        decode_to_wav(tmp_path / "a.mp3", tmp_path / "b.wav", rate=16000, channels=1,
                      tools=MediaTools(ffmpeg="ffmpeg", runner=RecordedFfmpeg(rc=1)))
    assert err.value.code == "decode_failed" and "bad input" in err.value.message


@pytest.mark.asyncio
async def test_a_run_with_a_source_sends_the_converted_wav_and_removes_it_after(tmp_path, monkeypatch):
    rec = tmp_path / "rec"
    fake_env(monkeypatch, rec)
    home = tmp_path / "dpc"
    install_binary(home)
    engine = make_engine(home)
    ffmpeg = RecordedFfmpeg()
    try:
        async with engine.in_use("a test"):
            await engine.start([whisper(tmp_path)])
            result = await engine.run_task("whisper", {"language": "en"}, source=tmp_path / "voice.ogg",
                                           rate=16000, channels=1, tools=MediaTools(ffmpeg="ffmpeg", runner=ffmpeg))
            with pytest.raises(MusicEngineError) as err:
                await engine.run_task("whisper", {}, source=tmp_path / "voice.ogg")  # no rate: refused
            assert err.value.code == "invalid_params"
        assert result["text"] == "hello from the fake"
        sent = json.loads(next(rec.glob("*-tasks-run.json")).read_text(encoding="utf-8"))["request"]
        assert sent["language"] == "en" and sent["audio"] == ffmpeg.calls[0][-1]
        assert Path(sent["audio"]).parent == home / "temp" / "audio-cpp" and not Path(sent["audio"]).exists()
        assert ffmpeg.calls[0][ffmpeg.calls[0].index("-ar") + 1] == "16000"
    finally:
        await engine.shutdown()


# -- the music service's engine set ------------------------------------------------------


class _Host(MusicCommandsMixin):
    def __init__(self, home):
        self.settings = Settings(home)


@pytest.mark.asyncio
async def test_the_music_service_has_audio_cpp_in_its_engine_set_and_status_but_no_job_type(tmp_path, monkeypatch):
    monkeypatch.setenv("DPC_HOME", str(tmp_path))
    host = _Host(tmp_path)
    engines = host._music_engine_set()
    assert isinstance(engines.get("audiocpp"), AudioCppServer)
    answer = await host.get_music_engine_status("audiocpp")
    assert answer["status"] == "ok" and answer["engine"]["key"] == "audiocpp"
    assert answer["engine"]["state"] == "not_installed" and "audiocpp" in answer["engines"]
    stopped = await host.stop_music_engine("audiocpp")
    assert stopped["status"] == "ok" and stopped["stopped"] is False
    report = MusicCapabilities(engines=dict(engines.items())).report()
    assert report["audiocpp"]["key"] == "audiocpp" and report["audiocpp"]["licence"]["key"] == "apache-2.0"
    assert "audiocpp" not in report["engines"]  # no song job names it
    assert "audiocpp_server" in process_registry.SUBSYSTEMS and "audiocpp_server" in process_registry.ENGINES


# -- a cancel's stop, the leftover inputs, the install line, the pin -----------------------------


@pytest.mark.asyncio
async def test_a_cancels_stop_posts_no_unload_and_removes_the_input_the_server_still_held(tmp_path, monkeypatch):
    rec = tmp_path / "rec"
    fake_env(monkeypatch, rec, "slow_run")
    monkeypatch.setenv("FAKE_AUDIOCPP_SLOW_S", "3")
    home = tmp_path / "dpc"
    install_binary(home)
    engine = make_engine(home)
    real_unlink = Path.unlink
    refused = []

    def held_once(self, *a, **kw):
        # As Windows answers while the server still reads the input: the run's own removal is refused once.
        if self.name.startswith(audiocpp.INPUT_PREFIX) and not refused:
            refused.append(self.name)
            raise PermissionError(13, "in use by another process")
        return real_unlink(self, *a, **kw)
    monkeypatch.setattr(Path, "unlink", held_once)
    try:
        async with engine.in_use("a test"):
            await engine.start([whisper(tmp_path)])
            run = asyncio.ensure_future(engine.run_task(
                "whisper", {}, source=tmp_path / "voice.ogg", rate=16000, channels=1,
                tools=MediaTools(ffmpeg="ffmpeg", runner=RecordedFfmpeg())))
            for _ in range(200):
                if routes(rec):
                    break
                await asyncio.sleep(0.025)
            assert routes(rec) == ["tasks-run"], "the run never reached the server"
            run.cancel()
            await asyncio.gather(run, return_exceptions=True)
            inputs = home / "temp" / "audio-cpp"
            assert refused and [p.name for p in inputs.glob("*.wav")] == refused  # kept: the server holds it
            assert await engine.stop(audiocpp.CANCEL_STOP) is True
        assert routes(rec) == ["tasks-run"]  # no unload: it would have waited for the dropped run
        assert not engine.alive() and not engine.card_lease.granted
        assert engine._last_exit["why"] == "cancelled"
        assert not list(inputs.glob("*.wav"))  # removed once the child was gone
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("stale", [2, 0], ids=["stale inputs", "none"])
async def test_a_start_sweeps_the_inputs_a_crash_left_and_keeps_one_a_run_holds(tmp_path, monkeypatch, caplog, stale):
    rec = tmp_path / "rec"
    fake_env(monkeypatch, rec)
    home = tmp_path / "dpc"
    install_binary(home)
    engine = make_engine(home)
    inputs = home / "temp" / "audio-cpp"
    inputs.mkdir(parents=True)
    for i in range(stale):
        (inputs / f"input-crash{i}.wav").write_bytes(b"RIFF" + b"\0" * 64)
    if stale:                                      # a caller's scratch folder a crash left
        (inputs / "work-crash").mkdir()
        (inputs / "work-crash" / "vocals.wav").write_bytes(b"RIFF")
    (inputs / "other.wav").write_bytes(b"RIFF")   # not an input: never touched
    held = engine._input_wav()                     # a run of this backend holds this one
    held_dir = await asyncio.to_thread(engine.work_dir)   # and this scratch folder
    try:
        with caplog.at_level(logging.INFO, logger="dpc_client_core.music.audiocpp"):
            async with engine.in_use("a test"):
                await engine.start([whisper(tmp_path)])
        assert sorted(p.name for p in inputs.iterdir()) == sorted(["other.wav", held.name, held_dir.name])
        swept = [r.getMessage() for r in caplog.records if "leftover input" in r.getMessage()]
        assert swept == ([f"audio.cpp: removed {stale + 1} leftover input(s) at the start"] if stale else [])
        engine.release_work_dir(held_dir)
        assert not held_dir.exists()
    finally:
        await engine.shutdown()


@pytest.mark.parametrize("alive", [False, True], ids=["stopped: re-read", "running: keeps its own"])
def test_the_install_line_reads_the_binary_setting_as_it_is_now(tmp_path, alive):
    home = tmp_path / "dpc"
    values = {"audiocpp_port": "0"}
    engine = make_engine(home)
    engine._config_source = lambda: read_config(lambda s, k, f=None: values.get(k, f), home)
    assert engine.install_info()["binary_present"] is False
    elsewhere = tmp_path / "bin" / BINARY_NAME
    elsewhere.parent.mkdir(parents=True)
    elsewhere.write_bytes(b"fake audiocpp_server")
    elsewhere.chmod(elsewhere.stat().st_mode | stat.S_IXUSR)
    values["audiocpp_binary"] = str(elsewhere)
    engine.alive = lambda: alive
    assert engine.install_info()["binary_present"] is (not alive)
    assert engine.config.binary == (audiocpp.default_binary(home) if alive else elsewhere)


@pytest.mark.parametrize("what", ["matches", "differs", "missing"])
def test_a_present_package_is_checked_against_its_pin(tmp_path, monkeypatch, what):
    home = tmp_path / "dpc"
    engine = make_engine(home)
    chosen = engine.ace_music_precision()
    if what != "missing":
        path = a_package(home, chosen.package, b"GGUF the pinned stand-in")
        pin_stand_in(monkeypatch, path, "ace_music", chosen.precision)
        if what == "differs":
            path.write_bytes(b"GGUF another file, same name")
    problem = engine.package_pin_problem("ace_music", chosen)
    if what == "matches":
        assert problem is None
        # The hash is the identity's: a record reads it from the cache, not from a second pass.
        assert engine._hashes.lookup(path, path.stat().st_size, path.stat().st_mtime_ns) is not None
        return
    if what == "differs":
        assert problem.startswith("the ACE Music V1 Flash package (Q8_0) differs from the one DPC pins")
        assert "delete ace-music-v1-flash-q8_0.gguf from audio.cpp's models folder" in problem
    else:
        assert problem.startswith("audio.cpp has no ACE Music V1 Flash package (Q8_0)")
    assert str(tmp_path) not in problem and tmp_path.name not in problem
