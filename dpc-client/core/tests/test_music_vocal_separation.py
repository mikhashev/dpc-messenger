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
from dpc_client_core.music import audiocpp as ac
from dpc_client_core.music import job_schemas as js
from dpc_client_core.music import lineage as mp_lineage
from dpc_client_core.music import provenance as mp_prov
from dpc_client_core.music.capabilities import EngineStatus, MusicCapabilities
from dpc_client_core.music.jobs import MusicJobError, MusicJobStore
from dpc_client_core.settings import Settings
from tests._music_job_commands_helpers import Service, library_tracks, without_tools
from tests.test_the_audio_cpp_server_is_started_by_dpc_and_unloads_its_model_when_it_lets_go_of_the_card import (
    install_binary,
)

# Historical identity values kept for provenance-compatibility assertions after retiring vocal_separator.py.
_LEGACY_ENGINE_ID = "audio-separator"
_LEGACY_MODEL_FILENAME = "vocals_mel_band_roformer.ckpt"
_LEGACY_MODEL_SIZE = 913106900
_LEGACY_MODEL_SHA256 = "87201f4d31afb5bc79993230fc49446918425574db48c01c405e44f365c7559e"
_LEGACY_SOURCE_URL = "https://huggingface.co/KimberleyJSN/melbandroformer/blob/ac9b0614ab3cd7f77219e18ba494dfd93956c348/MelBandRoformer.ckpt"
_LEGACY_LICENCE_URL = "https://huggingface.co/KimberleyJSN/melbandroformer/blob/ac9b0614ab3cd7f77219e18ba494dfd93956c348/README.md"
_LEGACY_LICENCE = "mit"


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


def _sep_store(tmp_path: Path, *, ac_ready: bool = True, ffmpeg_ok: bool = True) -> MusicJobStore:
    probe = lambda: EngineStatus(state="stopped", reason="installed", supervised=True)
    ac_stub = SimpleNamespace(
        status=lambda: EngineStatus(
            state="stopped" if ac_ready else "not_installed",
            reason="ready" if ac_ready else "audio.cpp is not installed",
            engine_id=ac.ENGINE_ID,
            name=ac.ENGINE_NAME,
            key=ac.KEY,
            supervised=True,
        ),
        vocal_separation_problem=lambda: None if ac_ready else "audio.cpp is not installed",
    )
    caps = MusicCapabilities(probe, engines={ac.KEY: ac_stub}, ffmpeg_probe=lambda: ffmpeg_ok)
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
        engine=ac.ENGINE_ID,
    )
    t2 = store.add_take(
        job["id"], variant=2, stem=js.STEM_ACCOMPANIMENT,
        file_uri=f"file:///music/{job['id']}_v2.flac", content_hash="sha256:" + "2" * 64,
        title="track_a (accompaniment)", seed=None, synth_batch_size=None, synth_batch_index=None,
        payload="separate.json", sample_rate=44100, channels=2, duration_s=12.5,
        engine=ac.ENGINE_ID,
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


# -- 2. Historical Provenance & Lineage Compatibility ------------------------------------------


def test_provenance_and_lineage(tmp_path: Path):
    lic = mp_prov.licence_record(_LEGACY_ENGINE_ID)
    assert lic["key"] == "mit" and lic["non_commercial"] is False

    identity = {
        "engine": _LEGACY_ENGINE_ID,
        "version": "0.49.1",
        "server_args": {"device": "cuda"},
        "models": {
            "separator": {
                "file": _LEGACY_MODEL_FILENAME,
                "sha256": f"sha256:{_LEGACY_MODEL_SHA256}",
                "bytes": _LEGACY_MODEL_SIZE,
                "size_bytes": _LEGACY_MODEL_SIZE,
                "source_url": _LEGACY_SOURCE_URL,
                "licence_url": _LEGACY_LICENCE_URL,
                "licence": _LEGACY_LICENCE,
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
    assert rec["models"][0]["source_url"] == _LEGACY_SOURCE_URL
    assert rec["models"][0]["licence_url"] == _LEGACY_LICENCE_URL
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


# -- 3. Agent Tool (`music_propose_job` separate_vocals & `music_list_takes` stem) -------------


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
        if cmd == "get_music_capabilities":
            return {
                "status": "ok",
                "capabilities": {
                    "job_types": {
                        "separate_vocals": {"status": "supported", "engine": "audiocpp", "uses_card": True}
                    }
                },
            }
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
    assert approvals and approvals[0]["card"]
    assert approvals[0]["music"]["engine"] == "audio.cpp"
    assert approvals[0]["music"]["uses_gpu"] is True
    assert approvals[0]["music"]["stems"] == ["vocal", "accompaniment"]

    line = agent_music._take_line({"take_id": "tak_1", "variant": 1, "stem": "vocal", "state": "pending", "file_exists": False})
    assert "stem vocal" in line


# -- 4. Commands wiring & legacy config.ini compatibility --------------------------------------


@pytest.mark.asyncio
async def test_vocal_separation_commands_wiring_and_legacy_config_compat(tmp_path: Path, monkeypatch):
    without_tools(monkeypatch)
    home = tmp_path / "dpc"
    home.mkdir(parents=True, exist_ok=True)
    # Legacy config.ini keys from the retired Python venv remain harmlessly readable.
    (home / "config.ini").write_text(
        "[music]\n"
        "vocal_separator_python = /legacy/venv/bin/python\n"
        "vocal_separator_models_dir = /legacy/models\n"
        "vocal_separator_device = cpu\n",
        encoding="utf-8",
    )
    legacy_settings = Settings(home)
    music_form = legacy_settings.get_music_settings()
    assert "vocal_separator_python" not in music_form
    assert "vocal_separator_models_dir" not in music_form
    assert "vocal_separator_device" not in music_form

    svc = Service(home)
    try:
        tracks = await library_tracks(svc, tmp_path / "lib2", names=("track_a.mp3",))
        tid = tracks["track_a.mp3"]
        caps_report = await svc.get_music_capabilities()
        assert caps_report["status"] == "ok"
        assert "vocal_separator" not in caps_report["capabilities"]
        assert "vocal_separator" not in caps_report["capabilities"]["engines"]

        checked = await svc.check_music_job(type=js.SEPARATE_VOCALS, track_id=tid, params={})
        assert checked["status"] == "error" and checked["code"] == "unsupported"

        # Asking to install the retired engine key returns a clean error, not a traceback.
        inst = await svc.install_music_model_files(engine="vocal_separator")
        assert inst["status"] == "error" and inst["code"] == "invalid_engine"

        # With audio.cpp binary + Mel-Band RoFormer package present, propose_music_job queues and get_music_take returns stem.
        home2 = tmp_path / "dpc2"
        install_binary(home2)
        pkg = ac.default_models_dir(home2) / ac.MEL_BAND_ROFORMER_PACKAGE
        pkg.parent.mkdir(parents=True, exist_ok=True)
        pkg.write_bytes(b"GGUF mel band roformer stand-in")
        svc2 = Service(home2)
        try:
            tracks2 = await library_tracks(svc2, tmp_path / "lib3", names=("track_b.mp3",))
            tid2 = tracks2["track_b.mp3"]
            proposed = await svc2.propose_music_job(type=js.SEPARATE_VOCALS, track_id=tid2, params={})
            assert proposed["status"] == "ok", proposed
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
