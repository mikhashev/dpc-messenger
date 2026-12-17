"""Tests for Mel-Band RoFormer vocal separation (`separate_vocals`)."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import sys
import types
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from dpc_client_core.dpc_agent.tools.registry import ToolContext
from dpc_client_core.managers import music_model_fetcher as mmf
from dpc_client_core.managers.card_lease import CardLease
from dpc_client_core.music import job_schemas as js
from dpc_client_core.music import lineage as mp_lineage
from dpc_client_core.music import provenance as mp_prov
from dpc_client_core.music import vocal_separator as vs
from dpc_client_core.music.capabilities import EngineStatus, MusicCapabilities
from dpc_client_core.music.engine_base import MusicEngineError
from dpc_client_core.music.jobs import MusicJobError, MusicJobStore
from dpc_client_core.music.runner import MusicJobRunner
from tests._music_job_commands_helpers import Service, library_tracks, without_tools


def _write_wav(path: Path, *, frames: int = 4410, rate: int = 44100, channels: int = 2) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(b"\x01\x00" * (frames * channels))
    data = buf.getvalue()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return data


def _local_source(**over):
    src = {
        "kind": "local",
        "title": "track_a",
        "content_hash": "sha256:" + "a" * 64,
        "duration_s": 12.5,
    }
    src.update(over)
    return src


def _sep_store(tmp_path: Path, *, vs_state: str = "stopped", ffmpeg_ok: bool = True) -> MusicJobStore:
    probe = lambda: EngineStatus(state="stopped", reason="installed", supervised=True)
    sep_stub = SimpleNamespace(
        status=lambda: EngineStatus(
            state=vs_state,
            reason="ready" if vs_state != "not_installed" else "missing model",
            engine_id=vs.ENGINE_ID,
            name=vs.ENGINE_NAME,
            key=vs.KEY,
            supervised=True,
        ),
        install_info=lambda: {
            "binary_present": vs_state != "not_installed",
            "model_files_present": vs_state != "not_installed",
            "download_name": "vocal-separator-models",
        },
    )
    caps = MusicCapabilities(probe, vocal_separator=sep_stub, ffmpeg_probe=lambda: ffmpeg_ok)
    store = MusicJobStore(tmp_path, capabilities=caps)
    store.open()
    return store


# -- 1. Schemas & Job Store --------------------------------------------------------------------


def test_job_schemas_separate_vocals_rules():
    assert js.SEPARATE_VOCALS in js.JOB_TYPES
    assert js.SEPARATE_VOCALS in js.NEW_TRACK_TYPES

    norm = js.normalize_params_separate_vocals({}, track_id="trk_1", source=_local_source())
    assert norm == {
        "source_track_id": "trk_1",
        "source_kind": "local",
        "source_title": "track_a",
        "source_content_hash": "sha256:" + "a" * 64,
        "source_duration_s": 12.5,
    }

    with pytest.raises(js.ParamsError) as err:
        js.normalize_params_separate_vocals({"variants": 2}, track_id="trk_1", source=_local_source())
    assert err.value.field == "variants"

    with pytest.raises(js.ParamsError) as err2:
        js.normalize_params_separate_vocals({"extra": 1}, track_id="trk_1", source=_local_source())
    assert err2.value.field == "extra"

    with pytest.raises(js.ParamsError) as err3:
        js.normalize_params_separate_vocals({}, track_id="trk_1", source=_local_source(kind="web"))
    assert err3.value.field == "source_kind"


def test_jobs_create_and_keep_both_stems(tmp_path: Path):
    store = _sep_store(tmp_path)

    with pytest.raises(MusicJobError) as web_err:
        store.create_job(js.SEPARATE_VOCALS, {}, track_id="trk_web", base_version_id="v0", source=_local_source(kind="web"))
    assert web_err.value.code == "listen_only_source"

    job = store.create_job(js.SEPARATE_VOCALS, {}, track_id="trk_1", base_version_id="v0", source=_local_source())
    assert job["state"] == js.QUEUED
    assert job["type"] == js.SEPARATE_VOCALS
    js.validate_job(job)

    store.write_payload(job["id"], "separate.json", b"{}", endpoint=None)
    store.start_job(job["id"])

    t1 = store.add_take(
        job["id"], variant=1, stem=js.STEM_VOCAL,
        file_uri=f"file:///music/{job['id']}_v1.flac", content_hash="sha256:" + "1" * 64,
        title="track_a (vocal)", seed=None, synth_batch_size=None, synth_batch_index=None,
        payload="separate.json", sample_rate=44100, channels=2, duration_s=12.5,
        engine=vs.ENGINE_ID,
    )
    t2 = store.add_take(
        job["id"], variant=2, stem=js.STEM_ACCOMPANIMENT,
        file_uri=f"file:///music/{job['id']}_v2.flac", content_hash="sha256:" + "2" * 64,
        title="track_a (accompaniment)", seed=None, synth_batch_size=None, synth_batch_index=None,
        payload="separate.json", sample_rate=44100, channels=2, duration_s=12.5,
        engine=vs.ENGINE_ID,
    )
    assert t1["stem"] == js.STEM_VOCAL
    assert t2["stem"] == js.STEM_ACCOMPANIMENT

    with pytest.raises(MusicJobError) as third_err:
        store.add_take(
            job["id"], variant=3, stem=js.STEM_VOCAL,
            file_uri=f"file:///music/{job['id']}_v3.flac", content_hash="sha256:" + "3" * 64,
            title="extra", seed=None, synth_batch_size=None, synth_batch_index=None,
            payload="separate.json",
        )
    assert third_err.value.code == "invalid_params"

    store.finish_job(job["id"])
    kept1 = store.keep_take(t1["id"])
    assert kept1["decision"] == js.ACCEPTED
    assert store.get_job(job["id"])["state"] == js.ACCEPTED

    # Crucial contract: keeping vocal must still allow keeping accompaniment.
    kept2 = store.keep_take(t2["id"])
    assert kept2["decision"] == js.ACCEPTED


# -- 2. Config, Fetcher, Provenance, Lineage ---------------------------------------------------


def test_fetcher_and_vocal_separator_config(tmp_path: Path):
    m = mmf.for_engine("vocal_separator")
    assert m.DOWNLOAD_NAME == "vocal-separator-models"
    assert m.LICENCE["key"] == "mit"
    assert m.FILES[0].target == vs.MODEL_FILENAME
    assert m.FILES[0].size == 913106900
    assert m.FILES[0].sha256 == vs.MODEL_SHA256

    cfg = vs.read_config(lambda _sec, _key, fb="": fb, tmp_path)
    expected_py = (tmp_path / "engines" / "vocal-separator" / ".venv" / (
        "Scripts/python.exe" if sys.platform == "win32" else "bin/python"
    ))
    assert cfg.python == expected_py
    assert cfg.models_dir == tmp_path / "models" / "music" / "vocal-separator"
    assert cfg.device == "auto"

    bad_cfg = vs.read_config(lambda _s, k, fb="": "invalid_dev" if k == "vocal_separator_device" else fb, tmp_path)
    assert bad_cfg.device == "auto"


def test_provenance_and_lineage(tmp_path: Path):
    lic = mp_prov.licence_record("audio-separator")
    assert lic["key"] == "mit" and lic["non_commercial"] is False

    identity = {
        "engine": vs.ENGINE_ID,
        "version": "0.49.1",
        "server_args": {"device": "cuda"},
        "models": {
            "separator": {
                "file": vs.MODEL_FILENAME,
                "sha256": f"sha256:{vs.MODEL_SHA256}",
                "bytes": vs.MODEL_SIZE,
                "size_bytes": vs.MODEL_SIZE,
                "source_url": vs.MODEL_SOURCE_URL,
                "licence_url": vs.MODEL_LICENCE_URL,
                "licence": vs.MODEL_LICENCE,
            }
        },
        "build_note": "isolated Python venv",
    }
    rec = mp_prov.build_vocal_separation_record(
        job_id="job_" + "1" * 16,
        variant=1,
        stem=js.STEM_VOCAL,
        created_at="2026-12-16T00:00:00Z",
        identity=identity,
        parent={
            "library_track_id": "trk_a",
            "content_hash": "sha256:" + "a" * 64,
            "parent_file_sha256": "sha256:" + "a" * 64,
            "version_id": "v0",
            "licence_key": "mit",
        },
        duration_received_s=10.0,
        loudness={"lufs_i": -14.0, "lra": 4.0, "true_peak_dbtp": -1.0, "measured_by": "ffmpeg", "measured_at": "2026-12-16T00:00:00Z"},
        engine_output={"format": "wav24", "sha256": "sha256:" + "b" * 64, "pcm_md5": "0" * 32, "sample_rate": 44100, "channels": 2, "bits": 16},
        postprocess={"tool": "ffmpeg", "codec": "flac"},
        output={"container": "flac", "file": "out_v1.flac", "pcm_md5": "0" * 32, "sample_rate": 44100, "channels": 2, "bits": 16},
        payloads={"separate.json": "sha256:" + "c" * 64},
    )
    assert rec["licence"]["key"] == "mit" and rec["licence"]["non_commercial"] is False
    assert rec["parents"][0]["edge_kind"] == "derive"
    assert rec["parents"][0]["op"] == "separate_vocals"
    assert rec["models"][0]["source_url"] == vs.MODEL_SOURCE_URL
    assert rec["models"][0]["licence_url"] == vs.MODEL_LICENCE_URL
    mp_prov.check_privacy(mp_prov.serialize(rec))

    nc_rec = mp_prov.build_vocal_separation_record(
        job_id="job_" + "2" * 16, variant=2, stem=js.STEM_ACCOMPANIMENT,
        created_at="2026-12-16T00:00:00Z", identity=identity,
        parent={"library_track_id": "trk_a", "content_hash": "sha256:" + "a" * 64, "licence_key": "cc-by-nc-4.0"},
        duration_received_s=10.0, loudness=None,
        engine_output={"format": "wav24"}, postprocess={}, output={"file": "out_v2.flac"},
    )
    assert nc_rec["licence"]["non_commercial"] is True

    # Lineage graph links both takes via derive edges
    store = _sep_store(tmp_path)
    job = store.create_job(js.SEPARATE_VOCALS, {}, track_id="trk_a", base_version_id="v0", source=_local_source())
    store.write_payload(job["id"], "separate.json", b"{}", endpoint=None)
    store.start_job(job["id"])
    t1 = store.add_take(
        job["id"], variant=1, stem=js.STEM_VOCAL, file_uri="file:///music/v1.flac",
        content_hash="sha256:" + "1" * 64, title="track_a (vocal)",
        seed=None, synth_batch_size=None, synth_batch_index=None, payload="separate.json",
    )
    t2 = store.add_take(
        job["id"], variant=2, stem=js.STEM_ACCOMPANIMENT, file_uri="file:///music/v2.flac",
        content_hash="sha256:" + "2" * 64, title="track_a (accompaniment)",
        seed=None, synth_batch_size=None, synth_batch_index=None, payload="separate.json",
    )
    store.finish_job(job["id"])
    graph = mp_lineage.build_lineage(store.list_jobs(), store.list_takes(job["id"]), job_id=job["id"], dpc_home_dir=tmp_path)
    derive_edges = [e for e in graph["edges"] if e["kind"] == "derive" and e["op"] == js.SEPARATE_VOCALS]
    assert {e["to"] for e in derive_edges} == {t1["id"], t2["id"]}


# -- 3. VocalSeparator CardLease, CPU bypass, subprocess & cancel ----------------------------


@pytest.mark.asyncio
async def test_vocal_separator_lease_cpu_bypass_and_process(tmp_path: Path):
    py = tmp_path / "venv_py"
    py.write_text("#!/bin/sh\n", encoding="utf-8")
    py.chmod(0o755)  # the installed check wants an executable on Linux and macOS (CI is Linux)
    models = tmp_path / "models"
    models.mkdir()
    (models / vs.MODEL_FILENAME).write_bytes(b"weights")

    # CPU config skips CardLease completely
    lease_cpu = MagicMock(spec=CardLease)
    sep_cpu = vs.VocalSeparator(vs.VocalSeparatorConfig(py, models, device="cpu", log_path=tmp_path / "vs.log"), tmp_path, card_lease=lease_cpu)
    assert sep_cpu.uses_gpu() is False
    async with sep_cpu.in_use("job cpu"):
        pass
    lease_cpu.use.assert_not_called()

    # GPU config acquires lease and releases when empty after body exits
    entered = []
    released = []

    class FakeLease:
        def use(self, what, **_kw):
            entered.append(what)

            class _CM:
                async def __aenter__(self_cm):
                    return object()

                async def __aexit__(self_cm, *args):
                    return False

            return _CM()

        def release_when_empty(self, why, holds=None):
            released.append((why, holds()))

        def release(self, why):
            released.append((why, False))

    sep_gpu = vs.VocalSeparator(vs.VocalSeparatorConfig(py, models, device="auto", log_path=tmp_path / "vs.log"), tmp_path, card_lease=FakeLease())
    assert sep_gpu.uses_gpu() is True
    async with sep_gpu.in_use("job gpu"):
        pass
    assert entered == ["job gpu"]
    assert len(released) == 1 and released[0][1] is False

    # _on_yield refuses while busy and yields nothing_to_give when idle
    sep_gpu._busy = True
    assert await sep_gpu._on_yield("other") == "refused"
    sep_gpu._busy = False
    assert await sep_gpu._on_yield("other") == "nothing_to_give"

    # separate() registers PID as launcher='model_child', detail='vocal_separator' and ends it
    inp = tmp_path / "in.wav"
    _write_wav(inp)
    out_dir = tmp_path / "out"

    reg_calls = []
    end_calls = []

    class FakeReg:
        def register(self, pid, **kw):
            reg_calls.append((pid, kw))

        def end(self, pid, rc):
            end_calls.append((pid, rc))

        def note_stop_sent(self, *args):
            pass

    class FakeProc:
        def __init__(self, *args, **kwargs):
            self.pid = 424242
            self.returncode = 0
            _write_wav(out_dir / "vocal.wav")
            _write_wav(out_dir / "accompaniment.wav")
            payload = {
                "vocal": str(out_dir / "vocal.wav"),
                "accompaniment": str(out_dir / "accompaniment.wav"),
                "device_used": "cpu",
                "audio_separator_version": "0.49.1",
                "torch_version": "2.13.0",
                "wall_s": 0.4,
                "peak_vram_mib": 0.0,
            }
            self.stdout = iter(["loading model...\n", "RESULT_JSON:" + json.dumps(payload) + "\n"])

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            return self.returncode

    with patch.object(vs._procreg, "get_registry", return_value=FakeReg()), \
         patch("dpc_client_core.music.vocal_separator.subprocess.Popen", FakeProc):
        res = await sep_cpu.separate(inp, out_dir)
    assert res.device_used == "cpu"
    assert res.vocal_wav.is_file() and res.accompaniment_wav.is_file()
    assert reg_calls and reg_calls[0][0] == 424242
    assert reg_calls[0][1]["launcher"] == "model_child"
    assert reg_calls[0][1]["detail"] == "vocal_separator"
    assert end_calls == [(424242, 0)]


# -- 4. Runner end-to-end (mocked separation -> 2 FLAC takes) ----------------------------------


@pytest.mark.asyncio
async def test_runner_separate_vocals_creates_two_stems(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(mp_prov, "_DEVICE_CACHE", {"gpu": "Test GPU", "driver": "580.0", "source": "test"})
    without_tools(monkeypatch)

    home = tmp_path / "dpc"
    svc = Service(home)
    try:
        tracks = await library_tracks(svc, tmp_path / "lib", names=("track_a.wav",))
        tid = tracks["track_a.wav"]
        lib = await svc._music()
        track_path = Path(lib.get_track_path(tid))
        _write_wav(track_path)
        new_hash = await lib.content_hash_of(track_path)
        lib._entries[tid]["content_hash"] = new_hash
        lib._entries[tid]["duration_s"] = 0.2
        entry = lib.get_entry(tid)

        class StubSep:
            def __init__(self):
                self.config = vs.VocalSeparatorConfig(tmp_path / "py", tmp_path / "m", device="cpu")
                self.card_lease = None

            def uses_gpu(self):
                return False

            def alive(self):
                return False

            def installed_problem(self):
                return None

            def status(self):
                return EngineStatus(state="stopped", reason="ready", engine_id=vs.ENGINE_ID, name=vs.ENGINE_NAME, key=vs.KEY, supervised=True)

            def install_info(self):
                return {"binary_present": True, "model_files_present": True, "download_name": "vocal-separator-models"}

            def in_use(self, *_a, **_kw):
                class _CM:
                    async def __aenter__(self_cm):
                        return None

                    async def __aexit__(self_cm, *args):
                        return False

                return _CM()

            async def separate(self, input_path: Path, out_dir: Path, *, check=None):
                out_dir.mkdir(parents=True, exist_ok=True)
                v = out_dir / "vocal.wav"
                a = out_dir / "accompaniment.wav"
                _write_wav(v, frames=4410)
                _write_wav(a, frames=4410)
                return vs.SeparationResult(
                    vocal_wav=v, accompaniment_wav=a, device_used="cpu",
                    engine_version="0.49.1", torch_version="2.13.0", wall_s=0.1, peak_vram_mib=0.0,
                    model_file=vs.MODEL_FILENAME, model_bytes=123, model_sha256="sha256:" + "d" * 64,
                    yaml_file=vs.YAML_FILENAME, yaml_sha256="e" * 64,
                )

        def fake_converter(wav: Path, flac: Path, tags: dict):
            flac.parent.mkdir(parents=True, exist_ok=True)
            flac.write_bytes(b"fLaC" + wav.read_bytes())

        sep = StubSep()
        caps = MusicCapabilities(lambda: EngineStatus(state="stopped", reason="ok", supervised=True),
                                 vocal_separator=sep, ffmpeg_probe=lambda: True)
        store = MusicJobStore(home, capabilities=caps)
        store.open()

        job = store.create_job(js.SEPARATE_VOCALS, {}, track_id=tid, base_version_id="v0", source=_local_source(duration_s=0.2, content_hash=entry.get("content_hash")))
        runner = MusicJobRunner(
            store, {js.ENGINE_YUE2: SimpleNamespace(alive=lambda: False)}, svc._music, dpc_home=home, converter=fake_converter,
            loudness_meter=lambda _p: {"lufs_i": -16.0, "lra": 3.0, "true_peak_dbtp": -2.0, "measured_by": "test", "measured_at": "2026-12-16T00:00:00Z"},
            qa_meter=lambda _p, **_kw: {"qa": None, "qa_report": {"stage": 1, "verdict": "passed", "gates": {g: {"status": "pass", "detail": "ok"} for g in js.QA_GATES}, "advisory": {}, "measurements": {}, "thresholds": {}, "measured_by": "test", "measured_at": "2026-12-16T00:00:00Z"}},
            vocal_separator=sep,
        )
        assert runner.has_pending_card_jobs() is False
        assert runner.runs(job) is True

        with patch("dpc_client_core.music.runner.read_flac_streaminfo", return_value=SimpleNamespace(sample_rate=44100, channels=2, bits_per_sample=16, total_samples=4410, duration_s=0.1, md5="0" * 32)), \
             patch("dpc_client_core.music.runner.pcm_md5_and_sha256", return_value=("0" * 32, "sha256:" + "1" * 64)):
            await runner.run_job(job["id"])

        done = store.get_job(job["id"])
        assert done["state"] == js.REVIEW, done
        takes = store.list_takes(job["id"])
        assert len(takes) == 2
        assert [(t["variant"], t["stem"]) for t in takes] == [(1, "vocal"), (2, "accompaniment")]

        # Both stems can be kept sequentially
        assert store.keep_take(takes[0]["id"])["decision"] == js.ACCEPTED
        assert store.keep_take(takes[1]["id"])["decision"] == js.ACCEPTED
    finally:
        await svc.stop_music_library()


# -- 5. Agent Tool (`music_propose_job` separate_vocals & `music_list_takes` stem) -------------


def test_agent_music_propose_separate_vocals_and_take_line(tmp_path: Path, monkeypatch):
    from dpc_client_core.dpc_agent.tools import music as agent_music

    agent_root = tmp_path / "agent"
    (agent_root / "logs").mkdir(parents=True, exist_ok=True)
    ctx = ToolContext(agent_root=agent_root, turn_class="owner", message_source="ui", conversation_id="chat-1")
    calls = []

    def fake_service(c, cmd, **kw):
        calls.append((cmd, kw))
        if cmd == "list_music_jobs":
            return {"status": "ok", "jobs": []}
        if cmd == "check_music_job":
            return {
                "status": "ok",
                "repeat": None,
                "params": {
                    "source_track_id": "trk_1",
                    "source_kind": "local",
                    "source_title": "track_a",
                    "source_content_hash": "sha256:" + "a" * 64,
                    "source_duration_s": 10.0,
                },
            }
        if cmd == "get_music_capabilities":  # no audio.cpp: the venv's device decides
            return {"status": "ok", "capabilities": {"job_types": {"separate_vocals": {"engine": "vocal_separator"}}}}
        if cmd == "get_music_settings":
            return {"status": "ok", "vocal_separator_device": "cpu"}
        if cmd == "propose_music_job":
            return {
                "status": "ok",
                "job": {
                    "id": "job_" + "a" * 16,
                    "state": "queued",
                    "requested_by": {"kind": "agent", "agent_id": "agent-1", "turn_id": "turn-1"},
                },
            }
        raise AssertionError(cmd)

    monkeypatch.setattr(agent_music, "_service_call", fake_service)
    monkeypatch.setattr(agent_music, "_requested_by", lambda _ctx: {"kind": "agent", "agent_id": "agent-1", "turn_id": "turn-1"})
    monkeypatch.setattr(agent_music, "_owner_asked", lambda _ctx: True)
    monkeypatch.setattr(agent_music, "_chat_scoped_music", lambda _ctx: False)
    monkeypatch.setattr(agent_music, "_turn_stopped", lambda _ctx: False)
    monkeypatch.setattr(agent_music, "_message_id", lambda: "msg-1")

    bad = agent_music.music_propose_job(ctx, type="separate_vocals", params={"track_id": "trk_1", "variants": 2})
    assert "takes no variants" in bad

    approvals = []
    core_mod = types.ModuleType("dpc_client_core.dpc_agent.tools.core")
    core_mod._await_schedule_approval = lambda _c, **kw: approvals.append(kw) or (True, "ok")
    monkeypatch.setitem(sys.modules, "dpc_client_core.dpc_agent.tools.core", core_mod)

    out = agent_music.music_propose_job(ctx, type="separate_vocals", params={"track_id": "trk_1"})
    assert "job_" in out
    assert approvals and approvals[0]["card"] == {}
    assert approvals[0]["music"]["stems"] == ["vocal", "accompaniment"]

    line = agent_music._take_line({"take_id": "tak_1", "variant": 1, "stem": "vocal", "state": "pending", "file_exists": False})
    assert "stem vocal" in line


@pytest.mark.asyncio
async def test_vocal_separator_cancel_and_commands_wiring(tmp_path: Path, monkeypatch):
    without_tools(monkeypatch)
    home = tmp_path / "dpc"
    py = tmp_path / "venv_py"
    py.write_text("#!/bin/sh\n", encoding="utf-8")
    py.chmod(0o755)  # the installed check wants an executable on Linux and macOS (CI is Linux)
    models = tmp_path / "models"
    models.mkdir()
    (models / vs.MODEL_FILENAME).write_bytes(b"weights")
    inp = tmp_path / "in.wav"
    _write_wav(inp)

    sep = vs.VocalSeparator(vs.VocalSeparatorConfig(py, models, device="cpu", log_path=tmp_path / "vs.log"), home)
    stops = []
    kills = []
    ends = []

    class SlowReg:
        def register(self, *_a, **_kw):
            pass

        def end(self, *a):
            ends.append(a[0])

        def note_stop_sent(self, pid, state, why):
            stops.append((pid, state, why))

    class SlowProc:
        def __init__(self, *_a, **_kw):
            self.pid = 77777
            self.returncode = None
            self.stdout = self._gen()

        def _gen(self):
            import time
            time.sleep(0.6)
            return iter([])

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            return 0

    check_calls = 0

    async def fail_check():
        nonlocal check_calls
        check_calls += 1
        if check_calls >= 2:
            raise asyncio.CancelledError()

    with patch.object(vs._procreg, "get_registry", return_value=SlowReg()), \
         patch("dpc_client_core.music.vocal_separator.subprocess.Popen", SlowProc), \
         patch("dpc_client_core.music.vocal_separator._kill_process_tree", lambda pid: kills.append(pid)):
        with pytest.raises(asyncio.CancelledError):
            await sep.separate(inp, tmp_path / "cancel_out", check=fail_check)
    assert stops and stops[0][0] == 77777
    assert kills == [77777]
    assert ends == [77777]  # the cancelled child's end reaches the registry, not only its stop

    # Commands wiring: check_music_job, propose_music_job, get_music_take (stem), install_music_model_files
    svc = Service(home)
    try:
        svc.model_download_service = SimpleNamespace(
            claim=lambda _n: True,
            release=lambda _n: None,
            already_downloading=lambda _n: {"error": "busy"},
            reset_decline=AsyncMock(return_value=True),
        )
        tracks = await library_tracks(svc, tmp_path / "lib2", names=("track_a.mp3",))
        tid = tracks["track_a.mp3"]
        caps_report = await svc.get_music_capabilities()
        assert caps_report["status"] == "ok"
        assert "vocal_separator" in caps_report["capabilities"]
        assert "vocal_separator" not in caps_report["capabilities"]["engines"]

        checked = await svc.check_music_job(type=js.SEPARATE_VOCALS, track_id=tid, params={})
        # Missing venv + weights yields unsupported in check_music_job
        assert checked["status"] == "error" and checked["code"] == "unsupported"

        # With vocal_separator binary present but models missing, install_music_model_files triggers dialog
        svc._vocal_separator_instance = sep
        (models / vs.MODEL_FILENAME).unlink()
        inst = await svc.install_music_model_files(engine="vocal_separator")
        assert inst["status"] == "ok" and inst["download_name"] == "vocal-separator-models"

        # Fresh service wired with installed `sep` queues propose_music_job and returns stem in get_music_take
        (models / vs.MODEL_FILENAME).write_bytes(b"weights")
        svc2 = Service(tmp_path / "dpc2")
        svc2._vocal_separator_instance = sep
        try:
            tracks2 = await library_tracks(svc2, tmp_path / "lib3", names=("track_b.mp3",))
            tid2 = tracks2["track_b.mp3"]
            proposed = await svc2.propose_music_job(type=js.SEPARATE_VOCALS, track_id=tid2, params={})
            assert proposed["status"] == "ok"
            jid = proposed["job"]["id"]
            assert proposed["job"]["state"] == js.QUEUED
            store = await svc2._music_jobs()
            store.write_payload(jid, "separate.json", b"{}", endpoint=None)
            store.start_job(jid)
            tk = store.add_take(
                jid, variant=1, stem=js.STEM_VOCAL, file_uri="file:///music/v1.flac",
                content_hash="sha256:" + "5" * 64, title="track_b (vocal)",
                seed=None, synth_batch_size=None, synth_batch_index=None, payload="separate.json",
            )
            got_take = await svc2.get_music_take(take_id=tk["id"])
            assert got_take["status"] == "ok" and got_take["take"]["stem"] == "vocal"
        finally:
            await svc2.stop_music_library()
    finally:
        await svc.stop_music_library()



@pytest.mark.skipif(os.name == "nt", reason="Windows has no executable bit to test")
def test_a_venv_python_that_is_not_executable_is_reported_not_installed(tmp_path: Path):
    py = tmp_path / "venv_py"
    py.write_text("#!/bin/sh\n", encoding="utf-8")
    py.chmod(0o644)
    models = tmp_path / "models"
    models.mkdir()
    (models / vs.MODEL_FILENAME).write_bytes(b"weights")
    sep = vs.VocalSeparator(vs.VocalSeparatorConfig(py, models, device="cpu", log_path=tmp_path / "vs.log"), tmp_path)
    assert "is not executable" in (sep.installed_problem() or "")
    py.chmod(0o755)
    assert "is not executable" not in (sep.installed_problem() or "")
