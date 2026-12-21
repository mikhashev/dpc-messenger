"""Stage 1 Commit 2: P2P `yue2.synth` and `peer_report` run on `audio.cpp` (ADR-054 S2/D8).

Covers:
1. `peer_report(["yue2.synth", "yue2.transcribe", "yue2.tokenize"])` without `yue2.cpp`,
   backed by `audio.cpp` packages.
2. `build_passport(engine="audio.cpp", ...)` includes `models`, `adapters`, `precision`,
   local licence, and passes `check_privacy`.
3. `remote_take_facts` + `passport_identity` (ADR-054 D8): recomputes `audio.cpp` licence
   locally from this node's table (tampered `mit` in passport becomes `cc-by-nc-4.0`,
   unknown file becomes `unknown`, peer's word stays in `asserted_by`).
4. `_music_model_of` reads `role="model"` for `audio.cpp` passports as well as `role="backbone"`.
5. `remote_job_params` accepts `YUE2_AUDIOCPP_BACKBONES` over P2P.
6. End-to-end `peer_calls.rebuild_call` + `peer_calls.run_yue2_synth` against
   `_fake_audiocpp_server.py` (`yue2` mode):
   - plain `stock` call and call with a dual-half LoRA adapter;
   - peer cancel stops `audio.cpp` cleanly and raises `_PeerCancelled` (NOT `CallCancelledByOwner`);
   - owner stop raises `CallCancelledByOwner`.
"""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from dpc_client_core.music import audiocpp as ac
from dpc_client_core.music import job_schemas as js
from dpc_client_core.music import peer_calls as pc
from dpc_client_core.music import provenance as prov
from dpc_client_core.music.capabilities import EngineStatus, MusicCapabilities
from dpc_client_core.music.engines import MusicEngines
from dpc_client_core.music.remote_engine import (
    passport_identity, remote_job_params, remote_take_facts,
)
from dpc_client_core.p2p_coordinator import _music_model_of
from tests._yue2_helpers import safetensors_bytes
from tests.test_a_stock_yue2_job_runs_on_audio_cpp_when_its_3b_package_is_here import STOCK, _stock_package
from tests.test_a_yue2_job_with_an_rs_ftw_backbone_runs_on_audio_cpp import V2, _package as _rs_package
from tests.test_the_audio_cpp_server_is_started_by_dpc_and_unloads_its_model_when_it_lets_go_of_the_card import (
    fake_env, install_binary, make_engine,
)

OWNER = "dpc-node-" + "c" * 32


def _write_adapter(loras: Path, name: str, keys) -> Path:
    folder = loras / name
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{name}.safetensors"
    path.write_bytes(safetensors_bytes(keys))
    return path


def _caps(ac_engine):
    return MusicCapabilities(engines={
        ac.KEY: ac_engine,
        js.ENGINE_YUE2: lambda: EngineStatus(state="not_installed", reason="absent"),
        js.ENGINE_ACESTEP: lambda: EngineStatus(state="not_installed", reason="absent"),
    }, ffmpeg_probe=lambda: True)


def test_peer_report_shares_yue2_steps_from_audio_cpp_without_yue2_cpp(tmp_path, monkeypatch):
    home = tmp_path / "dpc"
    install_binary(home)
    models = ac.default_models_dir(home)
    _stock_package(models, monkeypatch)
    loras = home / "models" / "music" / "yue2" / "loras"
    _write_adapter(loras, "voice-a", [
        "text_encoders.layers.0.self_attn.q_proj.lora_A.weight",
        "diffusion_model.layers.0.mlp.down_proj.lora_A.weight",
    ])
    engine = make_engine(home)
    caps = _caps(engine)

    report = caps.peer_report(["yue2.synth", "yue2.transcribe", "yue2.tokenize"], ["voice-a"])
    assert report["steps"]["yue2.synth"]["status"] == "shared"
    assert report["steps"]["yue2.transcribe"]["status"] == "unavailable"
    assert report["steps"]["yue2.tokenize"]["status"] == "unavailable"
    assert [a["name"] for a in report["adapters"]] == ["voice-a"]
    assert str(tmp_path) not in json.dumps(report)


def test_remote_job_params_allows_rs_ftw_backbones():
    report = {
        "name": "owner",
        "steps": {"yue2.synth": {"status": "shared", "state": "stopped"}},
        "adapters": [],
    }
    params = js.normalize_params_from_text({
        "engine": "yue2", "backbone": V2, "lyrics": "[verse]\nhello\n",
        "style": "indie rock", "duration_s": 30, "variants": 1,
    })
    out, _choice, why = remote_job_params(params, report, OWNER, at="2026-12-21T00:00:00Z")
    assert why is None and out["backbone"] == V2


def test_passport_d8_recomputes_audio_cpp_licence_locally_and_music_model_of():
    sent = {"model": "yue2-stock", "request": {"seed": 7, "lyrics": "la", "options": {"style": "folk"}}}
    identity = {
        "engine": "audio.cpp",
        "version": "0.1.0",
        "commit": "abc1234",
        "binaries": [{"file": "audiocpp_server.exe", "bytes": 100, "sha256": "sha256:" + "0" * 64}],
        "models": {
            "model": {"file": ac.YUE2_PRECISIONS[STOCK]["q8_0"].package.name, "bytes": 10,
                      "sha256": "sha256:" + "1" * 64, "licence": "cc-by-nc-4.0"},
            "vae": {"file": ac.YUE2_STOCK_VAE.name, "bytes": 5,
                    "sha256": "sha256:" + "2" * 64, "licence": "cc-by-nc-4.0"},
        },
        "adapters": [{"name": "voice-a", "source": {"file": "voice-a.safetensors", "bytes": 10,
                                                    "sha256": "sha256:" + "3" * 64}}],
    }
    passport, text = prov.build_passport(
        engine="audio.cpp",
        identity=identity,
        engine_output={"format": "wav", "sample_rate": 48000, "channels": 2, "bits": 16,
                       "duration_s": 30.0, "sha256": "sha256:" + "4" * 64, "latent_sha256": None},
        device={"gpu": "Test GPU", "driver": "580.0", "source": "test"},
        replay={"sent": sent, "replay": {"abc": "X:1\n", "semantic_tokens": "1,2,3"},
                "backbone": STOCK, "precision": "q8_0"},
    )
    assert passport["engine"] == "audio.cpp" and passport["precision"] == "q8_0"
    assert _music_model_of(passport) == ac.YUE2_PRECISIONS[STOCK]["q8_0"].package.name
    assert "C:\\" not in text

    # Tamper the peer-asserted licence to permissive "mit": peer MUST recompute cc-by-nc-4.0 locally!
    tampered = json.loads(text)
    tampered["licence"] = {"key": "mit", "non_commercial": False,
                           "components": [{"role": "weights", "name": "fake", "licence": "mit"}]}
    facts = remote_take_facts(OWNER, tampered)
    assert facts["engine"] == "audio.cpp" and facts["precision"] == "q8_0"
    assert facts["asserted_by"]["reported_licences"]["key"] == "mit"
    local_lic = prov.licence_record("audio.cpp", models=facts["identity"]["models"],
                                    adapters=facts["identity"]["adapters"])
    assert local_lic["non_commercial"] is True
    assert "cc-by-nc-4.0" in local_lic["key"]

    # Unknown filename in passport -> local licence MUST be unknown (never trusted).
    bad_file = json.loads(text)
    bad_file["models"] = [{"role": "model", "file": "mystery-model.gguf", "bytes": 10,
                           "sha256": "sha256:" + "5" * 64, "licence": "mit"}]
    bad_ident = passport_identity(bad_file)
    assert bad_ident["models"]["model"]["licence"] == prov.LICENCE_UNKNOWN


def test_peer_calls_on_audio_cpp_plain_adapter_cancel_and_owner_stop(tmp_path, monkeypatch):
    rec = tmp_path / "rec"
    fake_env(monkeypatch, rec, "yue2")
    home = tmp_path / "dpc"
    install_binary(home)
    models = ac.default_models_dir(home)
    _stock_package(models, monkeypatch)
    _rs_package(models)
    loras = home / "models" / "music" / "yue2" / "loras"
    _write_adapter(loras, "voice-a", [
        "text_encoders.layers.0.self_attn.q_proj.lora_A.weight",
        "diffusion_model.layers.0.mlp.down_proj.lora_A.weight",
    ])
    engine = make_engine(home)
    engines = MusicEngines({ac.KEY: engine}, poll_s=0.02)
    caps = _caps(engine)

    # 1. rebuild_call + run_yue2_synth plain & with adapter.
    params, body, vseed = pc.rebuild_call(
        caps, engine, pc.YUE2_SYNTH,
        {"engine": "yue2", "backbone": STOCK, "style": "folk ballad",
         "lyrics": "[verse]\nHello\n", "duration_s": 30,
         "adapters": [{"name": "voice-a", "music": 0.4, "sound": 0.3}]},
        seed=7, variant=1,
    )
    assert vseed == 7
    sent = json.loads(body.decode("utf-8"))
    assert sent["model"] == "yue2-stock" and sent["request"]["options"]["style"] == "folk ballad"

    folder = tmp_path / "call1"
    folder.mkdir()

    class _PeerCancelled(Exception):
        pass

    async def scenario():
        async def _wait_for_run(before: int, bound: float = 15.0) -> None:
            deadline = asyncio.get_running_loop().time() + bound
            while len(list(rec.glob("*-tasks-run.json"))) <= before:
                assert asyncio.get_running_loop().time() < deadline, "fake server did not record the run in time"
                await asyncio.sleep(0.02)

        try:
            out = await pc.run_yue2_synth(engines, engine, params, body, folder, timeout_s=30.0, poll_s=0.05)
            assert out["engine"] == "audio.cpp" and out["precision"] == "q8_0"
            assert out["wav"].is_file() and out["wav"].stat().st_size > 44
            assert out["identity"]["adapters"][0]["name"] == "voice-a"

            # 2. Owner stop mid-run -> CallCancelledByOwner (NOT generic error).
            # Keep slow_run longer than the server's graceful stop window (~15 s) so it cannot return 200 first.
            monkeypatch.setenv("FAKE_AUDIOCPP_MODE", "yue2,slow_run")
            monkeypatch.setenv("FAKE_AUDIOCPP_SLOW_S", "30")
            await engine.stop("ui_stop")
            params_plain, body_plain, _ = pc.rebuild_call(
                caps, engine, pc.YUE2_SYNTH,
                {"engine": "yue2", "backbone": STOCK, "style": "rock", "lyrics": "[verse]\nHi\n", "duration_s": 30},
                seed=8, variant=1,
            )
            f2 = tmp_path / "call2"
            f2.mkdir()
            before_owner = len(list(rec.glob("*-tasks-run.json")))
            task_owner = asyncio.create_task(
                pc.run_yue2_synth(engines, engine, params_plain, body_plain, f2, timeout_s=30.0, poll_s=0.05))
            await _wait_for_run(before_owner)
            await engine.stop("ui_stop")
            with pytest.raises(pc.CallCancelledByOwner):
                await task_owner

            # 3. Peer cancel mid-run -> raises _PeerCancelled (NOT CallCancelledByOwner!).
            f3 = tmp_path / "call3"
            f3.mkdir()
            cancelled = asyncio.Event()

            async def check_cancel():
                if cancelled.is_set():
                    raise _PeerCancelled("peer left")

            before_peer = len(list(rec.glob("*-tasks-run.json")))
            task_peer = asyncio.create_task(
                pc.run_yue2_synth(engines, engine, params_plain, body_plain, f3,
                                  timeout_s=30.0, poll_s=0.05, check=check_cancel))
            await _wait_for_run(before_peer)
            cancelled.set()
            with pytest.raises(_PeerCancelled):
                await task_peer
        finally:
            await engine.stop("ui_stop")

    asyncio.run(scenario())


def test_two_coordinators_end_to_end_audio_cpp_call_and_ledger(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock, MagicMock
    from dpc_client_core.music.jobs import MusicJobStore
    from dpc_client_core.node_ledger import NodeLedger
    from tests.test_a_peer_runs_one_music_call_on_another_nodes_yue2 import (
        Net, OWNER_DEVICE, PEER, Peer, _firewall,
    )
    from tests.test_p2p_coordinator import ProvedConnection, make_coordinator

    rec = tmp_path / "rec"
    fake_env(monkeypatch, rec, "yue2")
    monkeypatch.setattr(prov, "device_identity", lambda *a, **k: dict(OWNER_DEVICE))
    owner_home, peer_home = tmp_path / "owner", tmp_path / "peer"
    install_binary(owner_home)
    models = ac.default_models_dir(owner_home)
    _stock_package(models, monkeypatch)
    loras = owner_home / "models" / "music" / "yue2" / "loras"
    _write_adapter(loras, "voice-a", [
        "text_encoders.layers.0.self_attn.q_proj.lora_A.weight",
        "diffusion_model.layers.0.mlp.down_proj.lora_A.weight",
    ])
    ac_engine = make_engine(owner_home)
    owner_engines = MusicEngines({ac.KEY: ac_engine}, poll_s=0.02)
    owner_caps = _caps(ac_engine)
    owner_store = MusicJobStore(owner_home, capabilities=owner_caps)
    owner_store.open()

    owner_ledger = NodeLedger(tmp_path / "owner-ledger")
    peer_ledger = NodeLedger(tmp_path / "peer-ledger")
    owner, owner_svc = make_coordinator(peers={PEER: ProvedConnection(PEER)})
    peer, peer_svc = make_coordinator(peers={OWNER: ProvedConnection(OWNER)})
    owner._ledger = owner_ledger
    peer._ledger = peer_ledger
    owner_svc.firewall = _firewall(tmp_path, music={
        "enabled": True, "allow_nodes": [PEER], "allow_groups": [],
        "steps": ["yue2.synth"], "adapters": ["voice-a"],
    })
    owner_svc.settings.dpc_home_dir = owner_home
    owner_svc._music_jobs = AsyncMock(return_value=owner_store)
    owner_svc._music_engine_set = MagicMock(return_value=owner_engines)
    owner_svc._music_runner_instance = None
    owner_svc._music_qc_judge_alias = MagicMock(return_value=None)
    peer_svc.settings.dpc_home_dir = peer_home

    net = Net()
    net.wire(owner_svc, OWNER, peer)
    net.wire(peer_svc, PEER, owner)
    peer_box = Peer(peer_home, peer)

    async def scenario():
        await peer_box.library.open()
        peer_box.runner.start()
        try:
            rep = await peer.request_music_capabilities_from_peer(OWNER, timeout=10.0)
            assert rep["status"] == "success"
            assert rep["steps"]["yue2.synth"]["status"] == "shared"
            job = peer_box.propose({
                "engine": "yue2", "backbone": STOCK, "style": "folk ballad",
                "lyrics": "[verse]\nHello peer\n", "duration_s": 30, "variants": 1, "seed": 21,
                "adapters": [{"name": "voice-a", "music": 0.4, "sound": 0.3}],
            })
            done = await peer_box.wait_for(job["id"])
            await net.settle()
            assert done["state"] == js.REVIEW, done.get("state_reason")
            out_dir = peer_box.runner.generated_root / done["id"]
            [record] = [json.loads(p.read_text(encoding="utf-8")) for p in out_dir.glob("*_v1.json")]
            assert record["engine"] == "audio.cpp"
            assert record["computed_on"] == {"kind": js.COMPUTE_REMOTE_NODE, "node_id": OWNER}
            assert record["asserted_by"]["node_id"] == OWNER
            assert record["licence"]["non_commercial"] is True
            assert "cc-by-nc-4.0" in record["licence"]["key"]
            assert record["adapters"][0]["name"] == "voice-a"
            assert str(tmp_path) not in json.dumps(record)
            owner_rows = list(owner_ledger.rows())
            assert owner_rows and owner_rows[-1].get("model") == ac.YUE2_PRECISIONS[STOCK]["q8_0"].package.name
        finally:
            await peer_box.runner.stop()
            await ac_engine.stop("ui_stop")

    asyncio.run(scenario())
