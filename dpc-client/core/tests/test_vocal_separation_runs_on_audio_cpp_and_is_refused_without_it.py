"""ADR-058: a `separate_vocals` job runs solely on audio.cpp (Mel-Band RoFormer); the former Python venv
fallback was retired.

On audio.cpp: the package is registered in the server's config as family `mel_band_roformer`, task `sep`
(model management off) and loads at the run; the track reaches the server as a 44.1 kHz stereo WAV
(ffmpeg, a recorded stand-in that writes the header it was asked for); its named outputs `vocals` and
`instrumental` become the takes with stems `vocal` and `accompaniment`; the provenance names audio.cpp,
its commit, the package by name and sha256, and the MIT weights; the job holds audio.cpp's lease
`music:audiocpp`. The server is `_fake_audiocpp_server.py`, a real child process (mode `separation`).
"""

import asyncio
import hashlib
import io
import json
import subprocess
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from dpc_client_core.managers import music_model_fetcher as mmf
from dpc_client_core.music import audiocpp as ac
from dpc_client_core.music import job_schemas as js
from dpc_client_core.music import provenance as mp_prov
from dpc_client_core.music.capabilities import EngineStatus, MusicCapabilities
from dpc_client_core.music.identity import MediaTools
from dpc_client_core.music.jobs import MusicJobStore
from dpc_client_core.music.runner import MusicJobRunner
from tests._music_job_commands_helpers import Service, library_tracks, without_tools
from tests.test_the_audio_cpp_server_is_started_by_dpc_and_unloads_its_model_when_it_lets_go_of_the_card import (
    fake_env, install_binary, make_engine, pin_stand_in, starts,
)

PACKAGE_BYTES = b"GGUF mel band roformer stand-in"


def _wav(path: Path, *, frames: int = 4410, rate: int = 44100, channels: int = 2) -> None:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(b"\x05\x00" * (frames * channels))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(buf.getvalue())


class HeaderFfmpeg:
    """ffmpeg's stand-in: writes a WAV at the `-ar` and `-ac` it was given, so the server reads them."""

    def __init__(self):
        self.calls = []

    def __call__(self, cmd, *, timeout):
        self.calls.append(list(cmd))
        _wav(Path(cmd[-1]), frames=441, rate=int(cmd[cmd.index("-ar") + 1]), channels=int(cmd[cmd.index("-ac") + 1]))
        return subprocess.CompletedProcess(cmd, 0, b"", b"")


def _package(models_dir: Path, monkeypatch=None) -> Path:
    """The default package; with `monkeypatch`, pinned as it is, so a job's sha256 check passes."""
    path = models_dir / ac.MEL_BAND_ROFORMER_PACKAGE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(PACKAGE_BYTES)
    if monkeypatch is not None:
        pin_stand_in(monkeypatch, path, "mel_band_roformer", ac.MEL_BAND_ROFORMER_DEFAULT_PRECISION)
    return path


async def _job_and_runner(tmp_path: Path, monkeypatch, engine, *, duration_s=0.1, **runner_kw):
    """A library track, a queued `separate_vocals` job on it, and a runner with `engine` as audio.cpp."""
    monkeypatch.setattr(mp_prov, "_DEVICE_CACHE", {"gpu": "Test GPU", "driver": "580.0", "source": "test"})
    without_tools(monkeypatch)
    home = engine.dpc_home
    svc = Service(home)
    tracks = await library_tracks(svc, tmp_path / "lib", names=("track_a.wav",))
    tid = tracks["track_a.wav"]
    lib = await svc._music()
    track_path = Path(lib.get_track_path(tid))
    _wav(track_path)
    lib._entries[tid]["content_hash"] = await lib.content_hash_of(track_path)
    lib._entries[tid]["duration_s"] = duration_s
    entry = lib.get_entry(tid)
    engines = {js.ENGINE_YUE2: SimpleNamespace(alive=lambda: False), ac.KEY: engine}
    caps = MusicCapabilities(lambda: EngineStatus(state="stopped", reason="ok", supervised=True),
                             engines=engines, ffmpeg_probe=lambda: True)
    store = MusicJobStore(home, capabilities=caps)
    store.open()
    source = {"kind": "local", "title": "track_a", "content_hash": entry.get("content_hash"),
              **({"duration_s": duration_s} if duration_s is not None else {})}
    job = store.create_job(js.SEPARATE_VOCALS, {}, track_id=tid, base_version_id="v0", source=source)

    def converter(wav: Path, flac: Path, tags: dict):
        flac.parent.mkdir(parents=True, exist_ok=True)
        flac.write_bytes(b"fLaC" + wav.read_bytes())

    runner = MusicJobRunner(
        store, engines, svc._music, dpc_home=home, converter=converter, engine_poll_s=0.05,
        loudness_meter=lambda _p: {"lufs_i": -16.0, "lra": 3.0, "true_peak_dbtp": -2.0, "measured_by": "test",
                                   "measured_at": "2026-12-17T00:00:00Z"},
        qa_meter=lambda _p, **_kw: {"qa": None, "qa_report": {
            "stage": 1, "verdict": "passed", "gates": {g: {"status": "pass", "detail": "ok"} for g in js.QA_GATES},
            "advisory": {}, "measurements": {}, "thresholds": {}, "measured_by": "test",
            "measured_at": "2026-12-17T00:00:00Z"}},
        **runner_kw)
    return svc, store, caps, runner, job


def _flac_stubs():
    return (patch("dpc_client_core.music.runner.read_flac_streaminfo",
                  return_value=SimpleNamespace(sample_rate=44100, channels=2, bits_per_sample=16, total_samples=4410,
                                               duration_s=0.1, md5="0" * 32)),
            patch("dpc_client_core.music.runner.pcm_md5_and_sha256", return_value=("0" * 32, "sha256:" + "1" * 64)))


def _recorded(record: Path, route: str):
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(record.glob(f"[0-9][0-9][0-9]-{route}.json"))]


# -- on audio.cpp ------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("models_setting", [False, True], ids=["default models folder", "audiocpp_models_dir set"])
async def test_on_audio_cpp_the_outputs_become_the_two_takes_with_their_stems_and_provenance(
        tmp_path, monkeypatch, models_setting):
    monkeypatch.setattr(ac.audiocpp_fetcher, "card_seen", lambda: True)
    monkeypatch.setattr(ac.audiocpp_fetcher, "server_backend", lambda card: None if card else "cpu")
    rec = tmp_path / "rec"
    fake_env(monkeypatch, rec, "separation")
    home = tmp_path / "dpc"
    install_binary(home)
    settings = {"audiocpp_models_dir": str(tmp_path / "elsewhere")} if models_setting else {}
    engine = make_engine(home, settings)
    package = _package(tmp_path / "elsewhere" if models_setting else ac.default_models_dir(home), monkeypatch)
    ffmpeg = HeaderFfmpeg()
    monkeypatch.setattr(ac.MediaTools, "discover", staticmethod(lambda: MediaTools(ffmpeg="ffmpeg", runner=ffmpeg)))
    svc, store, caps, runner, job = await _job_and_runner(tmp_path, monkeypatch, engine)
    try:
        status = caps.job_type_status(js.SEPARATE_VOCALS)
        assert status["status"] == "supported" and status["engine"] == "audiocpp" and status["uses_card"] is True
        assert "Mel-Band RoFormer" in status["reason"]
        assert runner.has_pending_card_jobs() is True  # always on the card
        stubs = _flac_stubs()
        with stubs[0], stubs[1]:
            await runner.run_job(job["id"])

        done = store.get_job(job["id"])
        assert done["state"] == js.REVIEW, done
        takes = store.list_takes(job["id"])
        assert [(t["variant"], t["stem"], t["engine"]) for t in takes] == [
            (1, js.STEM_VOCAL, ac.ENGINE_ID), (2, js.STEM_ACCOMPANIMENT, ac.ENGINE_ID)]
        # `vocals` (samples 1) is the vocal take, `instrumental` (samples 2) the accompaniment.
        out_dir = runner.generated_root / job["id"]
        flacs = sorted(out_dir.glob("*.flac"))
        assert [f.read_bytes()[-2:] for f in flacs] == [b"\x01\x00", b"\x02\x00"]

        [start] = starts(rec)
        assert [(m["id"], m["family"], m["task"], m["lazy"]) for m in start["config"]["models"]] == [
            ("mel_band_roformer", "mel_band_roformer", "sep", True)]
        assert Path(start["config"]["models"][0]["path"]) == package
        assert start["config"]["ui_management"] is False and _recorded(rec, "models-load") == []
        run = _recorded(rec, "tasks-run")[0]
        assert run["model"] == "mel_band_roformer" and run["_input_wav"] == {"rate": 44100, "channels": 2}
        cmd = ffmpeg.calls[0]
        assert cmd[cmd.index("-ar") + 1] == "44100" and cmd[cmd.index("-ac") + 1] == "2"
        assert not list((home / "temp" / "audio-cpp").glob("*.wav"))  # the converted input is removed

        records = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(out_dir.glob("*_v[12].json"))]
        assert [r["stem"] for r in records] == [js.STEM_VOCAL, js.STEM_ACCOMPANIMENT]
        for r in records:
            assert r["engine"] == "audio.cpp" and r["engine_commit"] == "fake0000"
            assert r["parents"][0]["edge_kind"] == "derive" and r["parents"][0]["op"] == "separate_vocals"
            model = r["models"][0]
            assert model["file"] == "mel-band-roformer-f16.gguf" and model["licence"] == "mit"
            assert model["sha256"] == "sha256:" + hashlib.sha256(PACKAGE_BYTES).hexdigest()
            # The file as it came, in audio.cpp's GGUF repository at the pinned revision (not the original
            # weights', which the licence note names), and the licence at that revision.
            assert model["source_url"] == (f"https://huggingface.co/audio-cpp/audio.cpp-gguf/blob/"
                                           f"{mmf.AUDIOCPP_GGUF_REVISION}/Mel-Band-RoFormer-GGUF/"
                                           "mel-band-roformer-f16.gguf")
            assert model["licence_url"] == (f"https://huggingface.co/audio-cpp/audio.cpp-gguf/blob/"
                                            f"{mmf.AUDIOCPP_GGUF_REVISION}/README.md")
            own = {c["role"]: c["licence"] for c in r["licence"]["components"] if c["role"] != "parent"}
            assert own == {"engine": "apache-2.0", "weights": "mit"}  # the track's own licence is its parent's part
            assert str(tmp_path) not in json.dumps(r) and tmp_path.name not in json.dumps(r)  # names, never paths

        assert store.keep_take(takes[0]["id"])["decision"] == js.ACCEPTED
        assert store.keep_take(takes[1]["id"])["decision"] == js.ACCEPTED
        assert engine.busy is False and engine.card_lease.granted  # warm: the server keeps the card until asked
        assert await engine._yield_card("a contender") == "let_go" and not engine.card_lease.granted
    finally:
        await engine.shutdown()
        await svc.stop_music_library()


@pytest.mark.asyncio
async def test_an_audio_cpp_error_fails_the_job_with_the_servers_message(tmp_path, monkeypatch):
    rec = tmp_path / "rec"
    fake_env(monkeypatch, rec, "fail_run")
    home = tmp_path / "dpc"
    install_binary(home)
    engine = make_engine(home)
    _package(ac.default_models_dir(home), monkeypatch)
    monkeypatch.setattr(ac.MediaTools, "discover", staticmethod(lambda: MediaTools(ffmpeg="ffmpeg", runner=HeaderFfmpeg())))
    svc, store, _caps, runner, job = await _job_and_runner(tmp_path, monkeypatch, engine)
    try:
        await runner.run_job(job["id"])
        failed = store.get_job(job["id"])
        assert failed["state"] == js.FAILED
        assert "input sample rate 44100 does not match the model's 16000" in failed["state_reason"]
        assert store.list_takes(job["id"]) == []
        assert not (runner.generated_root / job["id"] / "stems.part").exists()
    finally:
        await engine.shutdown()
        await svc.stop_music_library()


@pytest.mark.asyncio
async def test_a_cancel_during_the_run_ends_the_job_and_stops_the_server_so_the_card_is_free_at_once(
        tmp_path, monkeypatch):
    rec = tmp_path / "rec"
    fake_env(monkeypatch, rec, "separation,slow_run")
    monkeypatch.setenv("FAKE_AUDIOCPP_SLOW_S", "3")
    home = tmp_path / "dpc"
    install_binary(home)
    engine = make_engine(home)
    _package(ac.default_models_dir(home), monkeypatch)
    monkeypatch.setattr(ac.MediaTools, "discover", staticmethod(lambda: MediaTools(ffmpeg="ffmpeg", runner=HeaderFfmpeg())))
    svc, store, _caps, runner, job = await _job_and_runner(tmp_path, monkeypatch, engine)
    try:
        task = asyncio.ensure_future(runner.run_job(job["id"]))
        for _ in range(400):  # until the run reached the server (the run itself waits 3 s there)
            if _recorded(rec, "tasks-run"):
                break
            await asyncio.sleep(0.025)
        assert _recorded(rec, "tasks-run"), "the run never reached the server"
        store.cancel_job(job["id"])
        runner.wake()
        await asyncio.wait_for(task, 30)

        assert store.get_job(job["id"])["state"] == js.CANCELLED
        assert store.list_takes(job["id"]) == []
        # audio.cpp has no cancel for a run: the server is stopped, so the card does not wait for the render.
        assert not engine.alive() and not engine.card_lease.granted and engine.busy is False
        assert engine._last_exit["why"] == "cancelled" and _recorded(rec, "tasks-unload_all_models") == []
        assert not list((home / "temp" / "audio-cpp").glob("*.wav"))  # the input went with the stop
        assert not (runner.generated_root / job["id"] / "stems.part").exists()
    finally:
        await engine.shutdown()
        await svc.stop_music_library()


# -- without audio.cpp or its package -----------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("binary,package,why", [
    (False, True, "audio.cpp is not installed"),
    (True, False, "audio.cpp has no Mel-Band RoFormer package (F16); download it with its Download button"),
], ids=["no audio.cpp", "audio.cpp without the package"])
async def test_without_audio_cpp_or_its_package_separation_is_unsupported_and_refused(
        tmp_path, monkeypatch, binary, package, why):
    rec = tmp_path / "rec"
    fake_env(monkeypatch, rec)
    home = tmp_path / "dpc"
    if binary:
        install_binary(home)
    if package:
        _package(ac.default_models_dir(home))
    engine = make_engine(home)
    svc, store, caps, runner, job = await _job_and_runner(tmp_path, monkeypatch, engine)
    try:
        report = caps.report()
        status = report["job_types"]["separate_vocals"]
        assert status["status"] == "unsupported" and status["engine"] is None and status["uses_card"] is False
        assert why in status["reason"]
        assert str(tmp_path) not in json.dumps(report) and tmp_path.name not in json.dumps(report)
        await runner.run_job(job["id"])
        refused = store.get_job(job["id"])
        assert refused["state"] == js.UNSUPPORTED
        assert why in refused["state_reason"]
        assert not engine.alive() and starts(rec) == []
    finally:
        await engine.shutdown()
        await svc.stop_music_library()


@pytest.mark.asyncio
@pytest.mark.parametrize("pinned", [True, False], ids=["the file is the pinned one", "the file differs"])
async def test_a_mel_band_package_that_differs_from_its_pin_fails_the_job_before_the_start(
        tmp_path, monkeypatch, pinned):
    rec = tmp_path / "rec"
    fake_env(monkeypatch, rec, "separation")
    home = tmp_path / "dpc"
    install_binary(home)
    engine = make_engine(home)
    path = _package(ac.default_models_dir(home), monkeypatch)
    if not pinned:
        path.write_bytes(b"GGUF other weights under the same name")
    monkeypatch.setattr(ac.MediaTools, "discover", staticmethod(lambda: MediaTools(ffmpeg="ffmpeg", runner=HeaderFfmpeg())))
    svc, store, _caps, runner, job = await _job_and_runner(tmp_path, monkeypatch, engine)
    try:
        stubs = _flac_stubs()
        with stubs[0], stubs[1]:
            await runner.run_job(job["id"])
        done = store.get_job(job["id"])
        if pinned:
            assert done["state"] == js.REVIEW and len(starts(rec)) == 1
        else:
            assert done["state"] == js.FAILED and starts(rec) == []
            assert done["state_reason"].startswith("the Mel-Band RoFormer package (F16) differs from the one DPC pins")
            assert tmp_path.name not in done["state_reason"]
    finally:
        await engine.shutdown()
        await svc.stop_music_library()


def test_the_models_folder_setting_is_saved_read_and_names_the_package(tmp_path, monkeypatch):
    from dpc_client_core.settings import Settings
    monkeypatch.setenv("DPC_HOME", str(tmp_path))
    settings = Settings(tmp_path)
    assert "audiocpp_models_dir = " in (tmp_path / "config.ini").read_text(encoding="utf-8")
    assert settings.get_music_settings()["audiocpp_models_dir"] == ""
    assert ac.read_config(settings.get, tmp_path).models_dir == tmp_path / "models" / "audio-cpp"
    settings.set_music_settings(audiocpp_models_dir=str(tmp_path / "packages"))
    fresh = Settings(tmp_path)
    assert fresh.get_music_settings()["audiocpp_models_dir"] == str(tmp_path / "packages")
    config = ac.read_config(fresh.get, tmp_path)
    assert config.models_dir == tmp_path / "packages"
    engine = ac.AudioCppServer(config, dpc_home=tmp_path)
    assert engine.package_path(ac.MEL_BAND_ROFORMER_PACKAGE) == (
        tmp_path / "packages" / "Mel-Band-RoFormer-GGUF" / "mel-band-roformer-f16.gguf")
    assert engine.mel_band_roformer_registration().path == (
        tmp_path / "packages" / "Mel-Band-RoFormer-GGUF" / "mel-band-roformer-f16.gguf")
    assert "models_root" not in engine.server_config(9993)
    with pytest.raises(ValueError, match="music.audiocpp_models_dir"):
        settings.set_music_settings(audiocpp_models_dir=5)


@pytest.mark.parametrize("uses_card", [True, False])
def test_the_agents_approval_card_states_the_card_for_vocal_separation(
        tmp_path, monkeypatch, uses_card):
    import sys
    import types
    from dpc_client_core.dpc_agent.tools import music as agent_music
    from dpc_client_core.dpc_agent.tools.registry import ToolContext

    agent_root = tmp_path / "agent"
    (agent_root / "logs").mkdir(parents=True, exist_ok=True)
    ctx = ToolContext(agent_root=agent_root, turn_class="owner", message_source="ui", conversation_id="chat-1")

    def fake_service(c, cmd, **kw):
        if cmd == "list_music_jobs":
            return {"status": "ok", "jobs": []}
        if cmd == "get_music_capabilities":
            return {"status": "ok", "capabilities": {
                "job_types": {"separate_vocals": {"status": "supported", "engine": "audiocpp", "uses_card": uses_card}}}}
        if cmd == "check_music_job":
            return {"status": "ok", "repeat": None, "params": {
                "source_track_id": "trk_1", "source_kind": "local", "source_title": "track_a",
                "source_content_hash": "sha256:" + "a" * 64, "source_duration_s": 10.0}}
        if cmd == "propose_music_job":
            return {"status": "ok", "job": {"id": "job_" + "a" * 16, "state": "queued",
                                            "requested_by": {"kind": "agent", "agent_id": "agent-1", "turn_id": "t"}}}
        raise AssertionError(cmd)

    monkeypatch.setattr(agent_music, "_service_call", fake_service)
    monkeypatch.setattr(agent_music, "_requested_by", lambda _ctx: {"kind": "agent", "agent_id": "agent-1", "turn_id": "t"})
    monkeypatch.setattr(agent_music, "_owner_asked", lambda _ctx: True)
    monkeypatch.setattr(agent_music, "_chat_scoped_music", lambda _ctx: False)
    monkeypatch.setattr(agent_music, "_turn_stopped", lambda _ctx: False)
    monkeypatch.setattr(agent_music, "_message_id", lambda: "msg-1")
    approvals = []
    core_mod = types.ModuleType("dpc_client_core.dpc_agent.tools.core")
    core_mod._await_schedule_approval = lambda _c, **kw: approvals.append(kw) or (True, "ok")
    monkeypatch.setitem(sys.modules, "dpc_client_core.dpc_agent.tools.core", core_mod)

    agent_music.music_propose_job(ctx, type="separate_vocals", params={"track_id": "trk_1"})
    [approval] = approvals
    assert bool(approval["card"]) is uses_card
    assert approval["music"]["engine"] == "audio.cpp"
    assert approval["music"]["uses_gpu"] is uses_card
    assert ("on the GPU" if uses_card else "on the CPU") in approval["about"]


def test_wav_duration_s_handles_empty_and_corrupt_files(tmp_path):
    import math

    empty = tmp_path / "empty.wav"
    empty.write_bytes(b"")
    corrupt = tmp_path / "corrupt.wav"
    corrupt.write_bytes(b"RIFF\x04\x00\x00\x00WAVEfmt ")
    for bad in (empty, corrupt):
        for rate in (44100, None):
            dur = ac._wav_duration_s(bad, rate=rate, channels=2)
            timeout = ac.mel_band_roformer_cpu_timeout_s(dur)
            assert math.isfinite(timeout) and timeout >= ac.MEL_BAND_ROFORMER_CPU_TIMEOUT_BASE_S


def test_on_cpu_backend_status_reports_cpu_with_slow_warning_and_uses_card_false(tmp_path, monkeypatch):
    monkeypatch.setattr(ac.audiocpp_fetcher, "card_seen", lambda: False)
    home = tmp_path / "dpc"
    install_binary(home)
    engine = make_engine(home)
    _package(ac.default_models_dir(home), monkeypatch)
    caps = MusicCapabilities(
        lambda: EngineStatus(state="stopped", reason="ok", supervised=True),
        engines={ac.KEY: engine},
        ffmpeg_probe=lambda: True,
    )
    status = caps.job_type_status(js.SEPARATE_VOCALS)
    assert status["status"] == "supported"
    assert status["engine"] == ac.KEY
    assert status["uses_card"] is False
    assert "on the CPU" in status["reason"]
    assert "slow" in status["reason"].lower()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case,duration_s,wav_s",
    [
        ("cpu_known_duration", 240.0, 10.0),
        ("cpu_unknown_duration", None, 10.0),
        ("gpu_default", 240.0, 10.0),
    ],
)
async def test_on_cpu_backend_separation_uses_duration_based_timeout_and_gpu_keeps_default(
        tmp_path, monkeypatch, case, duration_s, wav_s):
    on_cpu = case.startswith("cpu_")
    monkeypatch.setattr(ac.audiocpp_fetcher, "card_seen", lambda: not on_cpu)
    monkeypatch.setattr(ac.audiocpp_fetcher, "server_backend", lambda card: None if card else "cpu")
    rec = tmp_path / "rec"
    fake_env(monkeypatch, rec, "separation")
    home = tmp_path / "dpc"
    install_binary(home)
    engine = make_engine(home)
    _package(ac.default_models_dir(home), monkeypatch)

    class _DurationFfmpeg:
        def __call__(self, cmd, *, timeout):
            _wav(Path(cmd[-1]), frames=int(44100 * wav_s),
                 rate=int(cmd[cmd.index("-ar") + 1]), channels=int(cmd[cmd.index("-ac") + 1]))
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

    monkeypatch.setattr(ac.MediaTools, "discover", staticmethod(lambda: MediaTools(ffmpeg="ffmpeg", runner=_DurationFfmpeg())))
    svc, store, _caps, runner, job = await _job_and_runner(tmp_path, monkeypatch, engine, duration_s=duration_s)
    try:
        seen_timeouts = []
        real_post = engine._post_json

        async def spy_post(path, body, timeout):
            if path == "/v1/tasks/run":
                seen_timeouts.append(timeout)
            return await real_post(path, body, timeout)

        monkeypatch.setattr(engine, "_post_json", spy_post)
        seen_run_kw = []
        real_run_task = engine.run_task

        async def spy_run_task(*args, **kwargs):
            seen_run_kw.append(kwargs.get("timeout_s"))
            return await real_run_task(*args, **kwargs)

        monkeypatch.setattr(engine, "run_task", spy_run_task)
        stubs = _flac_stubs()
        with stubs[0], stubs[1]:
            await runner.run_job(job["id"])
        assert store.get_job(job["id"])["state"] == js.REVIEW
        assert len(seen_timeouts) == 1
        if case == "cpu_known_duration":
            assert seen_run_kw == [300.0 + 20.0 * 240.0]
            assert seen_timeouts[0] >= 300.0 + 20.0 * 240.0
        elif case == "cpu_unknown_duration":
            assert seen_run_kw == [None]
            assert seen_timeouts[0] >= 300.0 + 20.0 * 10.0
        else:
            assert seen_run_kw == [None]
            assert seen_timeouts[0] < 300.0 + 20.0 * 240.0
    finally:
        await engine.shutdown()
        await svc.stop_music_library()
