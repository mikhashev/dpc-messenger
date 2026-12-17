"""ADR-058, slice 1 of DPC-CANNOT-INSTALL-START-OR-STOP-AUDIO-CPP-AS-AN-ENGINE: DPC supervises one
`audiocpp_server` like its other music engines, and the model it loads leaves the card with the lease.

The server holds a lazily loaded model until told to unload (`idle_unload_ms` 0), so a yield posts
`unload_all_models` and keeps the server, and every stop posts it first; a server that will not unload
is stopped. A call is `POST /v1/models/load`, `POST /v1/tasks/run`, `POST /v1/tasks/unload_all_models`;
an error answer is `MusicEngineError`. Input audio goes through ffmpeg to the model's rate first. The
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
from dpc_client_core.music import audiocpp
from dpc_client_core.music.audiocpp import (
    BINARY_NAME, DEFAULT_PORT, LOOPBACK, MAX_LOADED_MODELS, AudioCppServer, decode_to_wav, read_config,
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
    exe = audiocpp.default_binary(home)
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_bytes(b"fake audiocpp_server")
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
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


# -- settings --------------------------------------------------------------------------


def test_the_settings_have_defaults_and_a_bad_value_falls_back(tmp_path):
    home = tmp_path / "dpc"
    config = read_config(lambda s, k, f=None: f, home)
    assert config.binary == home / "engines" / "audio.cpp" / audiocpp.RELEASE_TAG / BINARY_NAME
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


def test_the_command_binds_loopback_with_one_resident_model_and_model_management(tmp_path):
    home = tmp_path / "dpc"
    engine = AudioCppServer(read_config(lambda s, k, f=None: f, home), dpc_home=home)
    cmd = engine.build_command(9993)
    assert cmd[cmd.index("--host") + 1] == LOOPBACK and cmd[cmd.index("--port") + 1] == "9993"
    assert cmd[cmd.index("--max-loaded-models") + 1] == str(MAX_LOADED_MODELS) == "1"
    assert cmd[cmd.index("--idle-unload-ms") + 1] == "0"
    written = json.loads(Path(cmd[cmd.index("--config") + 1]).read_text(encoding="utf-8"))
    assert written["host"] == LOOPBACK and written["port"] == 9993
    assert written["lazy_load"] is True and written["max_loaded_models"] == 1 and written["idle_unload_ms"] == 0
    assert written["ui"] is False and written["ui_management"] is True and written["models"] == []
    assert written["models_root"] == str(home / "models" / "audio-cpp")
    assert "0.0.0.0" not in cmd and "0.0.0.0" not in json.dumps(written)


def test_a_missing_binary_is_not_installed_and_named(tmp_path):
    home = tmp_path / "dpc"
    status = make_engine(home).status()
    assert status.state == "not_installed" and BINARY_NAME in status.reason
    install_binary(home)
    status = make_engine(home).status()
    assert status.state == "stopped" and status.available and status.key == "audiocpp"


# -- the child -------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_start_reaches_a_healthy_server_once_and_stop_ends_it(tmp_path, monkeypatch):
    fake_env(monkeypatch, tmp_path / "rec")
    home = tmp_path / "dpc"
    install_binary(home)
    engine = make_engine(home)
    try:
        await asyncio.gather(engine.start(), engine.start())
        assert engine.status().state == "running", engine.status().reason
        assert engine.version == "0.0.0-fake (fake0000)"
        pid = engine.details()["pid"]
        entries = [e for e in process_registry.get_registry().open_entries() if e.launcher == "audiocpp_server"]
        assert [e.pid for e in entries] == [pid]
        health = await engine.health()
        assert health["status"] == "ok" and health["ui_management"] is True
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
async def test_a_build_without_model_management_fails_its_start_and_says_why(tmp_path, monkeypatch):
    fake_env(monkeypatch, tmp_path / "rec", "no_ui_management")
    home = tmp_path / "dpc"
    install_binary(home)
    engine = make_engine(home)
    try:
        with pytest.raises(MusicEngineError) as err:
            await engine.start()
        assert err.value.code == "start_failed" and "native model manager" in err.value.message
        assert engine.status().state == "error" and not engine.alive() and not engine.card_lease.granted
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
            await engine.start()
            answer = await engine.load_model("whisper", a_model(tmp_path), family="crisperwhisper", task="asr")
            assert answer == {"id": "whisper", "loaded": True, "reconfigured": False}
            assert engine.status().models == {"whisper": "whisper-large-v3-turbo-q8_0.gguf"}
        assert engine.card_lease.granted  # warm: the model stays with the grant until it is let go
        assert await engine.stop("ui_stop") is True
        assert routes(rec) == ["models-load", "tasks-unload_all_models"]
        assert not engine.card_lease.granted and not engine.alive()
        load = json.loads(next(rec.glob("*-models-load.json")).read_text(encoding="utf-8"))
        assert load == {"id": "whisper", "path": str(a_model(tmp_path)), "family": "crisperwhisper",
                        "task": "asr", "mode": "offline"}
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
            await engine.start()
            await engine.load_model("whisper", a_model(tmp_path), family="crisperwhisper", task="asr")
        assert await engine.card_lease.give_up_for("a contender") == "let_go"
        assert routes(rec)[-1] == "tasks-unload_all_models"  # the model goes first, then the process
        assert not engine.card_lease.granted and not engine.alive()
        # The next use starts the server again and loads again.
        async with engine.in_use("a second test"):
            await engine.start()
            await engine.load_model("whisper", a_model(tmp_path), family="crisperwhisper", task="asr")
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
            await engine.start()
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
            await engine.start()
            await engine.load_model("whisper", a_model(tmp_path), family="crisperwhisper", task="asr")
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
            await engine.start()
            await engine.load_model("sep", a_model(tmp_path, "mel-band-roformer-f16.gguf"),
                                    family="mel_band_roformer", task="sep")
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
            await engine.start()
            await engine.load_model("whisper", a_model(tmp_path), family="crisperwhisper", task="asr")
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
            await engine.start()
            await engine.load_model("whisper", a_model(tmp_path), family="crisperwhisper", task="asr")
            await engine.unload_all_models()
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
            await engine.start()
            await engine.load_model("whisper", a_model(tmp_path), family="crisperwhisper", task="asr")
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
