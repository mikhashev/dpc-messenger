"""Whisper on audio.cpp runs in an `audiocpp_server` of its own (Mike's call, DPC Project team chat 936-942, 2026-12-20;
Anti's points, #938): `AudioCppTranscriber`. It has its own card lease (`whisper:<alias>:audio.cpp`, kind transcription,
beside a busy music lease where the arithmetic fits), its own config, log, identity cache and input folder, so a voice
message neither waits behind a song generation nor unloads the music model, and the sweep of its inputs at its start and
stop never removes a live WAV of the music server's `temp/audio-cpp/`. It is stopped, not only unloaded, when it is idle
or yields the card. A CPU twin runs `--backend cpu` and holds no card.

The server is `_fake_audiocpp_server.py`, a real child process, so the process handling runs on Windows and on Linux CI
alike; ffmpeg is a recorded stand-in. No GPU, no model.
"""

import asyncio
import json
import sys
import time
from pathlib import Path

import pytest

from dpc_client_core.managers import card_lease as cl
from dpc_client_core.music import audiocpp as ac
from dpc_client_core.music import engine_base
from dpc_client_core.music.audiocpp import AudioCppServer, AudioCppTranscriber, NoCard
from dpc_client_core.music.engine_base import MusicEngineError
from dpc_client_core.music.identity import MediaTools
from tests.test_the_audio_cpp_server_is_started_by_dpc_and_unloads_its_model_when_it_lets_go_of_the_card import (
    FAKE_SERVER, RecordedFfmpeg, fake_env, install_binary, pin_stand_in, starts,
)

PACKAGE_KEY = "whisper_large_v3_turbo"


def voice_env(monkeypatch, record: Path, modes: str = ""):
    """The fake server as Whisper on audio.cpp answers (mode `whisper_voice`), plus any other modes."""
    fake_env(monkeypatch, record, ",".join(m for m in ("whisper_voice", modes) if m))


class FakeTranscriber(AudioCppTranscriber):
    """The real supervisor, launching the fake server script with the real flags."""

    def build_command(self, port):
        cmd = super().build_command(port)
        return [sys.executable, str(FAKE_SERVER), *cmd[1:]]


def whisper_package(home: Path, monkeypatch) -> Path:
    path = ac.default_models_dir(home) / ac.WHISPER_PACKAGE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"GGUF whisper stand-in")
    pin_stand_in(monkeypatch, path, PACKAGE_KEY, "q8_0")
    return path


def make_transcriber(home: Path, alias="turbo", *, cpu=False, idle_s=300.0, **kw) -> FakeTranscriber:
    import dataclasses

    def config():
        base = ac.read_config(lambda s, k, f=None: f, home)
        return dataclasses.replace(base, port=0, idle_stop_s=idle_s, backend="cpu" if cpu else None,
                                   log_path=home / "logs" / f"audiocpp-whisper-{ac.transcriber_slug(alias, cpu)}.log")
    return FakeTranscriber(config(), alias=alias, dpc_home=home, cpu=cpu, config_source=config, **kw)


@pytest.fixture(autouse=True)
def ffmpeg(monkeypatch):
    monkeypatch.setattr(MediaTools, "discover", classmethod(
        lambda cls, runner=None: MediaTools(ffmpeg="ffmpeg", ffprobe=None, runner=RecordedFfmpeg())))


def a_voice(tmp_path: Path) -> Path:
    path = tmp_path / "voice.ogg"
    path.write_bytes(b"OggS")
    return path


def runs(record: Path):
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(record.glob("[0-9][0-9][0-9]-tasks-run.json"))]


async def until(check, what, seconds=15.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check():
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"waited {seconds} s for {what}")


# -- what is its own ---------------------------------------------------------------------------------------------


def test_its_lease_is_its_own_kind_transcription_and_beside_a_busy_music_lease(tmp_path):
    home = tmp_path / "dpc"
    music = AudioCppServer(ac.read_config(lambda s, k, f=None: f, home), dpc_home=home)
    engine = make_transcriber(home, "turbo")
    lease = engine.card_lease
    assert lease.holder == "whisper:turbo:audio.cpp" and lease.kind == "transcription" and lease.ENGINE == ac.ENGINE_ID
    assert cl.lease_named("whisper:turbo:audio.cpp") is lease
    # the music server's lease is untouched, and the transformers Whisper's holder name is not taken
    assert cl.lease_named("music:audiocpp") is music.card_lease and music.card_lease.kind == "music"
    assert cl.lease_named("whisper:turbo") is None
    # L11's one cell: beside a busy music lease, never beside another Whisper or a supervisor
    assert lease.shares_with(music.card_lease) is True
    assert lease.shares_with(make_transcriber(home, "other").card_lease) is False
    assert lease.shares_with(SimpleNamespace_kind("embedder")) is False


def SimpleNamespace_kind(kind):
    from types import SimpleNamespace
    return SimpleNamespace(kind=kind)


def test_its_files_are_its_own_per_alias_and_the_music_servers_are_untouched(tmp_path):
    home = tmp_path / "dpc"
    music = AudioCppServer(ac.read_config(lambda s, k, f=None: f, home), dpc_home=home)
    one, two = make_transcriber(home, "turbo"), make_transcriber(home, "big@x")
    assert one.server_config_path != music.server_config_path != two.server_config_path
    assert one.server_config_path.parent == home / "temp" and music.server_config_path.parent == home / "music"
    assert one.inputs_dir == home / "temp" / "audio-cpp-whisper-turbo" != music.inputs_dir == home / "temp" / "audio-cpp"
    assert two.inputs_dir == home / "temp" / "audio-cpp-whisper-big-x"          # a name with a character a path dislikes
    assert one.log_path.name == "audiocpp-whisper-turbo.log" and music.log_path.name == "audiocpp-server.log"
    assert one._hashes.path != music._hashes.path != two._hashes.path
    # a CPU server of one alias has files of its own too, and a twin's `@cpu` is not doubled
    assert make_transcriber(home, "turbo", cpu=True).inputs_dir == home / "temp" / "audio-cpp-whisper-turbo-cpu"
    assert ac.transcriber_slug("turbo@cpu", True) == "turbo-cpu" == ac.transcriber_slug("turbo", True)


def test_it_registers_whisper_only_even_where_the_music_packages_are_here(tmp_path, monkeypatch):
    home = tmp_path / "dpc"
    whisper_package(home, monkeypatch)
    mel = ac.default_models_dir(home) / ac.MEL_BAND_ROFORMER_PACKAGE
    mel.parent.mkdir(parents=True)
    mel.write_bytes(b"GGUF")
    engine = make_transcriber(home)
    assert [m.id for m in engine._models_for_start()] == ["whisper_large_v3_turbo"]
    music = AudioCppServer(ac.read_config(lambda s, k, f=None: f, home), dpc_home=home)
    assert "whisper_large_v3_turbo" not in {m.id for m in music._models_for_start()}


def test_two_servers_do_not_sweep_each_others_inputs(tmp_path):
    home = tmp_path / "dpc"
    music = AudioCppServer(ac.read_config(lambda s, k, f=None: f, home), dpc_home=home)
    one, two = make_transcriber(home, "turbo"), make_transcriber(home, "other")
    left = {}
    for name, engine in (("music", music), ("one", one), ("two", two)):
        engine.inputs_dir.mkdir(parents=True)
        wav = engine.inputs_dir / "input-live.wav"
        wav.write_bytes(b"RIFF")
        folder = engine.inputs_dir / "work-live"
        folder.mkdir()
        left[name] = (wav, folder)
    # `one` sweeps at its start and stop: it removes what it left, and nothing of the other two
    assert one.sweep_inputs("test") == 2
    assert not left["one"][0].exists() and not left["one"][1].exists()
    for name in ("music", "two"):
        assert left[name][0].is_file() and left[name][1].is_dir(), name
    # and the music server's sweep leaves the transcribers' alone (the neighbour)
    two_wav = left["two"][0]
    assert music.sweep_inputs("test") == 2 and two_wav.is_file()


# -- one call ------------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_call_starts_the_server_registers_only_whisper_and_sends_the_file_whole_with_language_auto(
        tmp_path, monkeypatch):
    home, record = tmp_path / "dpc", tmp_path / "record"
    install_binary(home)
    whisper_package(home, monkeypatch)
    voice_env(monkeypatch, record)
    engine = make_transcriber(home)
    try:
        answer = await engine.transcribe(a_voice(tmp_path), audio_s=4.0, purpose="voice message")
        assert answer["text"] == "heard in ru. second part" and answer["language"] == "ru"
        assert answer["provider"] == "local_whisper_audiocpp" and answer["duration"] == 4.0
        assert answer["segments"] == [{"start": 1.0, "end": 2.5, "text": "heard in ru."},
                                      {"start": 3.0, "end": 4.0, "text": "second part"}]
        [sent] = runs(record)
        assert sent["model"] == "whisper_large_v3_turbo"
        assert sent["request"]["language"] == "auto" and sent["request"]["return_timestamps"] is True
        # one request for the whole file: no chunks, and no voice-activity model anywhere (Mike, team chat 942)
        assert sent["_input_wav"] is None or sent["_input_wav"]["rate"] == 16000
        [start] = starts(record)
        assert [m["id"] for m in start["config"]["models"]] == ["whisper_large_v3_turbo"]
        assert start["config"]["models"][0]["family"] == "crisperwhisper"
        assert start["config"]["port"] != ac.DEFAULT_PORT and "--backend" not in start["argv"]
        assert engine.card_lease.granted and engine.alive()
    finally:
        await engine.shutdown()
    assert not engine.card_lease.granted


@pytest.mark.asyncio
async def test_the_ffmpeg_conversion_is_to_a_16_khz_mono_wav_in_its_own_folder(tmp_path, monkeypatch):
    home, record = tmp_path / "dpc", tmp_path / "record"
    install_binary(home)
    whisper_package(home, monkeypatch)
    voice_env(monkeypatch, record)
    seen = []

    class Spy(RecordedFfmpeg):
        def __call__(self, cmd, *, timeout):
            seen.append(list(cmd))
            return super().__call__(cmd, timeout=timeout)
    monkeypatch.setattr(MediaTools, "discover", classmethod(
        lambda cls, runner=None: MediaTools(ffmpeg="ffmpeg", ffprobe=None, runner=Spy())))
    engine = make_transcriber(home)
    try:
        await engine.transcribe(a_voice(tmp_path))
    finally:
        await engine.shutdown()
    cmd = seen[0]
    assert cmd[cmd.index("-ar") + 1] == "16000" and cmd[cmd.index("-ac") + 1] == "1"
    assert Path(cmd[-1]).parent == home / "temp" / "audio-cpp-whisper-turbo"
    assert not (home / "temp" / "audio-cpp").exists()          # nothing in the music server's folder
    assert list((home / "temp" / "audio-cpp-whisper-turbo").glob("input-*.wav")) == []   # removed after the run


@pytest.mark.asyncio
@pytest.mark.parametrize("asked,sent,language", [("ru", "ru", "ru"), ("de", "de", "de"), ("auto", "auto", "ru"),
                                                 (None, "auto", "ru"), ("  ", "auto", "ru")])
async def test_a_language_the_caller_gave_is_sent_as_it_is_and_auto_is_the_default(
        tmp_path, monkeypatch, asked, sent, language):
    home, record = tmp_path / "dpc", tmp_path / "record"
    install_binary(home)
    whisper_package(home, monkeypatch)
    voice_env(monkeypatch, record)
    engine = make_transcriber(home)
    try:
        answer = await engine.transcribe(a_voice(tmp_path), language=asked)
    finally:
        await engine.shutdown()
    assert runs(record)[0]["request"]["language"] == sent and answer["language"] == language


@pytest.mark.asyncio
async def test_a_binary_that_refuses_auto_is_explained_and_never_asked_again_without_a_language(tmp_path, monkeypatch):
    home, record = tmp_path / "dpc", tmp_path / "record"
    install_binary(home)
    whisper_package(home, monkeypatch)
    voice_env(monkeypatch, record, "whisper_upstream")
    engine = make_transcriber(home)
    try:
        with pytest.raises(MusicEngineError) as err:
            await engine.transcribe(a_voice(tmp_path))
        assert err.value.code == ac.AUTO_UNSUPPORTED_CODE
        assert "language=auto" in err.value.message and "translation" in err.value.message
        assert "DPC's own audio.cpp build" in err.value.message and "<|auto|>" not in err.value.message
        # exactly one request reached the server, and it said `auto`: no retry with `en`, `None` or no language
        assert [r["request"].get("language") for r in runs(record)] == ["auto"]
        # asked again, the same binary is not started for it (the answer would be the same)
        with pytest.raises(MusicEngineError) as again:
            await engine.transcribe(a_voice(tmp_path))
        assert again.value.code == ac.AUTO_UNSUPPORTED_CODE and len(runs(record)) == 1
        # the neighbour: a language the caller sets goes through on the same binary
        answer = await engine.transcribe(a_voice(tmp_path), language="ru")
        assert answer["language"] == "ru" and [r["request"]["language"] for r in runs(record)] == ["auto", "ru"]
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_a_server_that_refuses_timestamps_is_asked_for_the_text_alone_in_the_same_language(tmp_path, monkeypatch):
    home, record = tmp_path / "dpc", tmp_path / "record"
    install_binary(home)
    whisper_package(home, monkeypatch)
    voice_env(monkeypatch, record, "whisper_no_timestamps")
    engine = make_transcriber(home)
    try:
        answer = await engine.transcribe(a_voice(tmp_path))
    finally:
        await engine.shutdown()
    sent = [r["request"] for r in runs(record)]
    assert [r["language"] for r in sent] == ["auto", "auto"] and "return_timestamps" not in sent[1]
    assert answer["text"] == "heard in ru. second part" and answer["segments"] == []


def test_it_can_serve_only_where_the_binary_the_package_and_ffmpeg_are_here(tmp_path, monkeypatch):
    home = tmp_path / "dpc"
    engine = make_transcriber(home)
    assert "audio.cpp is not installed" in engine.problem() and str(home) not in engine.problem()
    install_binary(home)
    assert "no Whisper large-v3-turbo package" in engine.problem()
    path = whisper_package(home, monkeypatch)
    assert engine.problem() is None
    # the neighbours: a package that is not the one pinned, and no ffmpeg
    path.write_bytes(b"GGUF another file")
    assert "differs from the one DPC pins" in engine.problem()
    path.write_bytes(b"GGUF whisper stand-in")
    monkeypatch.setattr(MediaTools, "discover", classmethod(lambda cls, runner=None: MediaTools()))
    assert "ffmpeg is not on PATH" in engine.problem()


# -- the lease and the idle stop -----------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_it_is_stopped_when_it_is_idle_and_the_card_goes_back(tmp_path, monkeypatch):
    home, record = tmp_path / "dpc", tmp_path / "record"
    install_binary(home)
    whisper_package(home, monkeypatch)
    voice_env(monkeypatch, record)
    engine = make_transcriber(home, idle_s=1.0)
    try:
        await engine.transcribe(a_voice(tmp_path))
        assert engine.alive() and engine.card_lease.granted          # warm after the call: the idle stop is what ends it
        await until(lambda: engine.state == "stopped", "the idle stop")
        assert not engine.alive() and not engine.card_lease.granted
        # the next call starts it again (a second start of the same fake)
        await engine.transcribe(a_voice(tmp_path))
        assert engine.alive() and len(starts(record)) == 2
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_it_never_idles_out_while_a_call_holds_it_and_idle_never_is_a_long_figure(tmp_path, monkeypatch):
    home, record = tmp_path / "dpc", tmp_path / "record"
    install_binary(home)
    whisper_package(home, monkeypatch)
    voice_env(monkeypatch, record, "slow_run")
    monkeypatch.setenv("FAKE_AUDIOCPP_SLOW_S", "2")
    engine = make_transcriber(home, idle_s=0.5)
    try:
        answer = await engine.transcribe(a_voice(tmp_path))      # the run outlasts the idle seconds: busy, not idle
        assert answer["text"] and len(starts(record)) == 1
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_a_yield_for_another_holder_stops_the_idle_server_but_not_one_that_hears(tmp_path, monkeypatch):
    home, record = tmp_path / "dpc", tmp_path / "record"
    install_binary(home)
    whisper_package(home, monkeypatch)
    voice_env(monkeypatch, record, "slow_run")
    monkeypatch.setenv("FAKE_AUDIOCPP_SLOW_S", "2")
    engine = make_transcriber(home)
    try:
        call = asyncio.ensure_future(engine.transcribe(a_voice(tmp_path)))
        await until(lambda: engine.busy, "the call to hold the server")
        assert await engine._yield_card("a contender") == "refused" and engine.alive()
        await call
        assert await engine._yield_card("a contender") == "let_go"
        assert not engine.alive() and not engine.card_lease.granted     # stopped, so no CUDA context stays behind
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_a_cancelled_call_stops_the_server_since_audio_cpp_cannot_cancel_a_run(tmp_path, monkeypatch):
    home, record = tmp_path / "dpc", tmp_path / "record"
    install_binary(home)
    whisper_package(home, monkeypatch)
    voice_env(monkeypatch, record, "slow_run")
    monkeypatch.setenv("FAKE_AUDIOCPP_SLOW_S", "30")
    monkeypatch.setattr(engine_base, "STOP_GRACE_S", 1.0)   # the fake finishes its 30 s run before it stops: the kill ends it
    engine = make_transcriber(home)
    try:
        call = asyncio.ensure_future(engine.transcribe(a_voice(tmp_path)))
        await until(lambda: engine.busy and len(runs(record)) == 1, "the run to reach the server")
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        await until(lambda: not engine.alive(), "the stop after the cancel", 30.0)
        assert not engine.card_lease.granted
    finally:
        await engine.shutdown()


# -- the CPU twin ----------------------------------------------------------------------------------------------------


def test_the_launcher_passes_backend_only_where_asked_and_the_music_server_the_one_its_build_needs(tmp_path, monkeypatch):
    home = tmp_path / "dpc"

    def music_cmd():
        return AudioCppServer(ac.read_config(lambda s, k, f=None: f, home), dpc_home=home).build_command(9993)
    monkeypatch.setattr(ac.audiocpp_fetcher, "server_backend", lambda card: "vulkan")   # DPC's Linux build, a card seen
    assert music_cmd()[music_cmd().index("--backend") + 1] == "vulkan"
    monkeypatch.setattr(ac.audiocpp_fetcher, "server_backend", lambda card: None)       # its Windows build, a card seen
    assert "--backend" not in music_cmd()
    cpu_cmd = make_transcriber(home, "turbo", cpu=True).build_command(0)
    assert cpu_cmd[cpu_cmd.index("--backend") + 1] == "cpu"
    gpu_cmd = make_transcriber(home, "turbo").build_command(0)
    assert "--backend" not in gpu_cmd                       # the server's own default (cuda)
    # the neighbour: another word is passed as it is (a Mac's `metal`)
    import dataclasses
    engine = make_transcriber(home, "mac")
    engine.config = dataclasses.replace(engine.config, backend="metal")
    assert engine.build_command(0)[engine.build_command(0).index("--backend") + 1] == "metal"


@pytest.mark.asyncio
async def test_a_cpu_server_runs_backend_cpu_holds_no_card_and_leaves_the_registry_alone(tmp_path, monkeypatch):
    home, record = tmp_path / "dpc", tmp_path / "record"
    install_binary(home)
    whisper_package(home, monkeypatch)
    voice_env(monkeypatch, record)
    engine = make_transcriber(home, "turbo@cpu", cpu=True)
    assert isinstance(engine.card_lease, NoCard) and cl.lease_named("whisper:turbo@cpu:audio.cpp") is None
    try:
        answer = await engine.transcribe(a_voice(tmp_path), audio_s=4.0)
        assert answer["text"] and engine.alive()
        [start] = starts(record)
        assert start["argv"][start["argv"].index("--backend") + 1] == "cpu"
        assert cl.queue_snapshot().get("holders") in (None, [])        # it is nobody's holder of the card
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_a_server_that_does_not_start_is_the_did_not_start_error_before_any_audio(tmp_path, monkeypatch):
    home, record = tmp_path / "dpc", tmp_path / "record"
    install_binary(home)
    whisper_package(home, monkeypatch)
    voice_env(monkeypatch, record, "exit_at_start")
    for cpu in (True, False):
        engine = make_transcriber(home, "turbo@cpu" if cpu else "turbo", cpu=cpu)
        try:
            with pytest.raises(ac.TranscriberDidNotStart):
                await engine.transcribe(a_voice(tmp_path))
            assert runs(record) == [] and not engine.alive()
            assert cpu or not engine.card_lease.granted         # a GPU server gave the card back
        finally:
            await engine.shutdown()


# -- Anti's and Zcode's review of 506aed3f: a CPU alias named like a twin is not the twin ------------------------------


@pytest.mark.parametrize("alias, cpu", [("x@cpu", True), ("x-cpu", True), ("x-cpu", False), ("x", False),
                                        ("x", True), ("x-cpu@cpu", True), ("x cpu", True)])
def test_every_alias_and_side_has_a_slug_of_its_own(alias, cpu):
    pairs = [("x@cpu", True), ("x-cpu", True), ("x-cpu", False), ("x", False), ("x-cpu@cpu", True), ("x cpu", True)]
    mine = ac.transcriber_slug(alias, cpu)
    # `x` on the CPU and `x`'s twin `x@cpu` are one alias's CPU server (an alias is on one side at a time)
    others = [ac.transcriber_slug(a, c) for a, c in pairs if (a, c) != (alias, cpu) and {a, alias} != {"x", "x@cpu"}]
    assert mine not in others, (alias, cpu, mine, others)
    assert ac.transcriber_slug(alias, cpu) == mine                       # stable


def test_a_cpu_alias_named_like_a_twin_has_files_apart_from_the_twin():
    twin = ac.transcriber_slug("x@cpu", True)
    named = ac.transcriber_slug("x-cpu", True)
    assert twin == "x-cpu" and named != twin and named.startswith("x-cpu-") and named.endswith("-cpu")
    assert named != ac.transcriber_slug("x-cpu", False)                   # the same alias on the GPU, apart too
    assert ac.transcriber_slug("y-cpu", True) != named                    # per alias
