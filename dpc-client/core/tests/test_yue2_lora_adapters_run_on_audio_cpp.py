"""Stage 1 Commit 1: YuE2 LoRA adapters (at most 1 AR + 1 NAR per session) run on audio.cpp.

Covers:
1. NAR key remapping (`remap_audiocpp_nar_key`) and safetensors header rewriting
   (`split_adapter(..., remap_nar=True)` / `copy_adapter(..., remap_nar=True)`), preserving
   tensor bytes verbatim and keeping `.split-audiocpp/` separate from yue2.cpp's `.split/`.
2. `yue2_adapters_fit` and `yue2_adapter_slots` (single dual-half, 1 AR + 1 NAR from two
   single-half adapters, 2 AR / 2 NAR refused).
3. End-to-end `MusicJobRunner` with `_fake_audiocpp_server.py` (`yue2` mode):
   - dual-half voice adapter (AR + NAR) sent via `yue2.ar_lora` / `yue2.nar_lora` with scales;
   - instrumental adapter sends `[instrumental]` lyrics and records `engine_choice`;
   - adapter swap / scale change restarts the server, and a plain no-LoRA job clears them;
   - pre-card missing instrumental adapter falls back to ACE-Step;
   - on-card lazy-load HTTP 500 naming `yue2.ar_lora` (`FAKE_BAD_LORA`) falls back to ACE-Step;
   - provenance records `adapters` (file, bytes, sha256, scale), licence, and zero local paths.
4. `capabilities.py`: `choose_engine` on audio.cpp `stock` instrumental, `check_params`
   (`1 AR + 1 NAR` accepted, `>1` refused), `_form_info` fallback without yue2.cpp,
   `yue2_runs_on().runs_on_with_adapter`.
"""

import asyncio
import json
import struct
from pathlib import Path

import pytest

from dpc_client_core.music import audiocpp as ac
from dpc_client_core.music import job_schemas as js
from dpc_client_core.music import provenance as mp_prov
from dpc_client_core.music import yue2_adapters as y2
from dpc_client_core.music.capabilities import EngineStatus, MusicCapabilities
from dpc_client_core.music.engine_base import MusicEngineError
from dpc_client_core.music.engines import MusicEngines
from dpc_client_core.music.jobs import MusicJobStore
from dpc_client_core.music.library import MusicLibrary
from dpc_client_core.music.identity import MediaTools
from dpc_client_core.music.runner import MusicJobRunner
from tests._acestep_helpers import fake_flac, fake_loudness, fake_qa, install_fake_engine, make_engine as make_ace
from tests._music_job_commands_helpers import Service, without_tools
from tests._yue2_helpers import safetensors_bytes
from tests.test_a_stock_yue2_job_runs_on_audio_cpp_when_its_3b_package_is_here import STOCK, _stock_package
from tests.test_a_text_job_on_ace_music_runs_on_audio_cpp_one_request_per_variant import _recorded
from tests.test_the_audio_cpp_server_is_started_by_dpc_and_unloads_its_model_when_it_lets_go_of_the_card import (
    fake_env, install_binary, make_engine, starts,
)


def _write_adapter(folder: Path, filename: str, keys, metadata=None, *, prefix_bytes=b"", name: str = "") -> Path:
    dest = folder / name if name else folder
    dest.mkdir(parents=True, exist_ok=True)
    path = dest / filename
    data = safetensors_bytes(keys, metadata=metadata)
    path.write_bytes(prefix_bytes + data if prefix_bytes else data)
    return path


def _read_tensor_map(path: Path):
    header, start = y2.read_safetensors_header(path)
    raw = path.read_bytes()
    out = {}
    for k, meta in header.items():
        if k == "__metadata__":
            continue
        a, b = meta["data_offsets"]
        out[k] = raw[start + a:start + b]
    return header, out


# -- 1. Key remapping & split/copy cache --------------------------------------------------------


@pytest.mark.parametrize("src,expected", [
    ("diffusion_model.model.layers.0.mlp.down_proj.lora_A.weight",
     "model.layers.0.nar_mlp.down_proj.lora_A.weight"),
    ("diffusion_model.layers.12.self_attn.q_proj.lora_B.weight",
     "model.layers.12.nar_self_attn.q_proj.lora_B.weight"),
    ("model.layers.3.mlp.gate_proj.lora_A.weight",
     "model.layers.3.nar_mlp.gate_proj.lora_A.weight"),
    ("layers.7.self_attn.v_proj.lora_B.weight",
     "model.layers.7.nar_self_attn.v_proj.lora_B.weight"),
    # Already nar_-prefixed or non-layer NAR keys stay intact after stripping diffusion_model.
    ("diffusion_model.model.layers.0.nar_mlp.down_proj.lora_A.weight",
     "model.layers.0.nar_mlp.down_proj.lora_A.weight"),
    ("diffusion_model.vae2llm.weight", "vae2llm.weight"),
    # AR keys remain unchanged.
    ("text_encoders.model.layers.0.self_attn.q_proj.lora_A.weight",
     "text_encoders.model.layers.0.self_attn.q_proj.lora_A.weight"),
    ("layers.0.self_attn.q_proj.lora_A.weight",
     "model.layers.0.nar_self_attn.q_proj.lora_A.weight"),  # bare layer only passed for NAR half
])
def test_remap_audiocpp_nar_key_rewrites_only_unprefixed_nar_layers(src, expected):
    assert y2.remap_audiocpp_nar_key(src) == expected


def test_split_adapter_remaps_nar_keys_verbatim_and_keeps_yue2_cpp_split_separate(tmp_path):
    src = _write_adapter(
        tmp_path / "src", "voice-a.safetensors",
        [
            "text_encoders.model.layers.0.self_attn.q_proj.lora_A.weight",
            "text_encoders.model.layers.0.self_attn.q_proj.lora_B.weight",
            "diffusion_model.model.layers.1.mlp.down_proj.lora_A.weight",
            "diffusion_model.model.layers.1.mlp.down_proj.lora_B.weight",
        ],
        metadata={"rank": "16"},
    )
    _orig_hdr, orig_tensors = _read_tensor_map(src)

    cpp_dir = tmp_path / ".split"
    ac_dir = tmp_path / ".split-audiocpp"
    cpp_halves = y2.split_adapter(src, "voice-a", cpp_dir)
    ac_halves = y2.split_adapter(src, "voice-a", ac_dir, remap_nar=True)

    # yue2.cpp cache stays untouched (keeps diffusion_model.)
    cpp_nar_hdr, _ = _read_tensor_map(cpp_dir / cpp_halves["sound"]["file"])
    assert "diffusion_model.model.layers.1.mlp.down_proj.lora_A.weight" in cpp_nar_hdr

    # audio.cpp cache remaps NAR keys only; AR keys and tensor bytes stay identical.
    ac_ar_hdr, ac_ar_tensors = _read_tensor_map(ac_dir / ac_halves["music"]["file"])
    assert "text_encoders.model.layers.0.self_attn.q_proj.lora_A.weight" in ac_ar_hdr
    assert ac_ar_tensors["text_encoders.model.layers.0.self_attn.q_proj.lora_A.weight"] == \
        orig_tensors["text_encoders.model.layers.0.self_attn.q_proj.lora_A.weight"]

    ac_nar_hdr, ac_nar_tensors = _read_tensor_map(ac_dir / ac_halves["sound"]["file"])
    assert "model.layers.1.nar_mlp.down_proj.lora_A.weight" in ac_nar_hdr
    assert "diffusion_model.model.layers.1.mlp.down_proj.lora_A.weight" not in ac_nar_hdr
    assert ac_nar_tensors["model.layers.1.nar_mlp.down_proj.lora_A.weight"] == \
        orig_tensors["diffusion_model.model.layers.1.mlp.down_proj.lora_A.weight"]


def test_copy_adapter_keeps_bare_ar_unchanged_and_remaps_whole_nar(tmp_path):
    inst = _write_adapter(
        tmp_path / "src", "inst.safetensors",
        ["layers.0.self_attn.q_proj.lora_A.weight", "layers.0.self_attn.q_proj.lora_B.weight"],
    )
    nar_whole = _write_adapter(
        tmp_path / "src", "nar-only.safetensors",
        ["diffusion_model.model.layers.2.mlp.up_proj.lora_A.weight"],
    )
    dest = tmp_path / ".split-audiocpp"

    h_inst = y2.copy_adapter(inst, "inst", "music", dest, remap_nar=True)
    assert (dest / h_inst["music"]["file"]).read_bytes() == inst.read_bytes()

    h_nar = y2.copy_adapter(nar_whole, "nar-only", "sound", dest, remap_nar=True)
    hdr, tensors = _read_tensor_map(dest / h_nar["sound"]["file"])
    assert "model.layers.2.nar_mlp.up_proj.lora_A.weight" in hdr
    _, orig_tensors = _read_tensor_map(nar_whole)
    assert tensors["model.layers.2.nar_mlp.up_proj.lora_A.weight"] == \
        orig_tensors["diffusion_model.model.layers.2.mlp.up_proj.lora_A.weight"]


def test_copy_adapter_cleans_up_tmp_on_truncated_tensor(tmp_path):
    # Craft a safetensors header claiming more tensor bytes than exist on disk.
    header = {
        "diffusion_model.model.layers.0.mlp.down_proj.lora_A.weight": {
            "dtype": "F32", "shape": [4, 4], "data_offsets": [0, 64]
        }
    }
    hb = json.dumps(header).encode("utf-8")
    src = tmp_path / "truncated.safetensors"
    src.write_bytes(struct.pack("<Q", len(hb)) + hb + b"\x00" * 8)
    dest = tmp_path / ".split-audiocpp"
    with pytest.raises(ValueError, match="ends inside tensor data"):
        y2.copy_adapter(src, "trunc", "sound", dest, remap_nar=True)
    assert not list(dest.glob("*.tmp"))


# -- 2. Adapter fit & slot resolution -----------------------------------------------------------


def test_adapters_fit_and_slot_resolution(tmp_path):
    home = tmp_path / "dpc"
    install_binary(home)
    loras = home / "models" / "music" / "yue2" / "loras"
    _write_adapter(loras, "ar-only.safetensors", ["layers.0.self_attn.q_proj.lora_A.weight"], name="ar-only")
    _write_adapter(loras, "ar-two.safetensors", ["layers.0.self_attn.q_proj.lora_A.weight"], name="ar-two")
    _write_adapter(loras, "nar-only.safetensors", ["diffusion_model.layers.0.mlp.down_proj.lora_A.weight"], name="nar-only")
    _write_adapter(loras, "dual.safetensors", [
        "text_encoders.layers.0.self_attn.q_proj.lora_A.weight",
        "diffusion_model.layers.0.mlp.down_proj.lora_A.weight",
    ], name="dual")
    engine = make_engine(home)
    engine.prepare_yue2_adapters()

    assert engine.yue2_adapters_fit([]) == (True, None)
    assert engine.yue2_adapters_fit([{"name": "dual", "music": 0.4, "sound": 0.3}])[0] is True
    assert engine.yue2_adapters_fit([
        {"name": "ar-only", "music": 0.7},
        {"name": "nar-only", "sound": 0.5},
    ])[0] is True

    ok_2ar, why_2ar = engine.yue2_adapters_fit([{"name": "ar-only"}, {"name": "ar-two"}])
    assert ok_2ar is False and "one music (AR) and one sound (NAR)" in why_2ar

    ok_dual_plus, _ = engine.yue2_adapters_fit([{"name": "dual"}, {"name": "ar-only"}])
    assert ok_dual_plus is False

    # None scale falls back cleanly to 1.0 instead of TypeError.
    ar_slot, nar_slot = engine.yue2_adapter_slots([
        {"name": "ar-only", "music": None},
        {"name": "nar-only", "sound": 0.5},
    ])
    assert ar_slot is not None and ar_slot[1] == 1.0
    assert nar_slot is not None and nar_slot[1] == 0.5
    assert ".split-audiocpp" in str(nar_slot[0])

    with pytest.raises(MusicEngineError) as exc:
        engine.yue2_adapter_slots([{"name": "ar-only"}, {"name": "ar-two"}])
    assert exc.value.code == "invalid_adapter"


# -- 3. End-to-end MusicJobRunner tests ---------------------------------------------------------


def _rig(tmp_path, monkeypatch, *, with_ace=False, inst_name="test-inst", extra_settings=None):
    rec = tmp_path / "rec"
    fake_env(monkeypatch, rec, "yue2,ace_step" if with_ace else "yue2")
    monkeypatch.setattr(mp_prov, "_DEVICE_CACHE", {"gpu": "Test GPU", "driver": "580.0", "source": "test"})
    without_tools(monkeypatch)
    home = tmp_path / "dpc"
    install_binary(home)
    settings = {"yue2_instrumental_adapter": inst_name, **(extra_settings or {})}
    ac_engine = make_engine(home, settings)
    _stock_package(ac.default_models_dir(home), monkeypatch)
    engines_map = {ac.KEY: ac_engine}
    caps_map = {ac.KEY: ac_engine, js.ENGINE_YUE2: lambda: EngineStatus(state="not_installed", reason="absent")}
    if with_ace:
        install_fake_engine(home)
        real_pin_problem = ac_engine.package_pin_problem
        monkeypatch.setattr(
            ac_engine, "package_pin_problem",
            lambda family, *args, **kwargs: None if family == ac.ACE_STEP_FAMILY else real_pin_problem(family, *args, **kwargs),
        )
        ace_engine = make_ace(home)
        engines_map[js.ENGINE_ACESTEP] = ace_engine
        caps_map[js.ENGINE_ACESTEP] = ace_engine
    else:
        caps_map[js.ENGINE_ACESTEP] = lambda: EngineStatus(state="not_installed", reason="absent")
    engines = MusicEngines(engines_map, poll_s=0.02)
    caps = MusicCapabilities(engines=caps_map, ffmpeg_probe=lambda: True)
    store = MusicJobStore(home, capabilities=caps)
    store.open()
    svc = Service(home)
    svc._music_jobs = lambda: store
    library = MusicLibrary(home, tools=MediaTools(ffmpeg=None, ffprobe=None), save_delay_s=0.01)
    async def _get_library():
        return library

    runner = MusicJobRunner(
        store, engines, _get_library, dpc_home=home,
        converter=fake_flac, card_poll_s=0.02, engine_poll_s=0.02,
        loudness_meter=fake_loudness, qa_meter=fake_qa,
    )
    return home, rec, ac_engine, caps, store, runner, library


def _wait_done(store, job_id, timeout_s=15.0):
    async def wait():
        deadline = asyncio.get_running_loop().time() + timeout_s
        while asyncio.get_running_loop().time() < deadline:
            job = store.get_job(job_id)
            if job["state"] in (js.REVIEW, "done", "failed", "unsupported", "cancelled"):
                return job
            await asyncio.sleep(0.05)
        raise AssertionError(f"job {job_id} did not settle: {store.get_job(job_id)['state']}")

    return wait()


def test_end_to_end_voice_adapter_swap_and_revert_to_plain(tmp_path, monkeypatch):
    home, rec, ac_engine, caps, store, runner, library = _rig(tmp_path, monkeypatch)
    loras = home / "models" / "music" / "yue2" / "loras"
    _write_adapter(loras, "voice-v1.safetensors", [
        "text_encoders.model.layers.0.self_attn.q_proj.lora_A.weight",
        "diffusion_model.model.layers.0.mlp.down_proj.lora_A.weight",
    ], name="voice-v1")

    j1_holder = {}

    async def scenario():
        runner.start()
        try:
            # 1. Job with dual-half voice adapter.
            j1 = store.create_job(js.GENERATE_FROM_TEXT, {
                "engine": "yue2", "backbone": STOCK, "style": "folk ballad",
                "lyrics": "[verse]\nHello world\n", "duration_s": 30, "variants": 1, "seed": 7,
                "adapters": [{"name": "voice-v1", "music": 0.4, "sound": 0.3}],
            })
            runner.wake()
            j1 = await _wait_done(store, j1["id"])
            assert j1["state"] == js.REVIEW, j1.get("state_reason")
            j1_holder["id"] = j1["id"]

            # 2. Same adapter, different scale -> must restart server.
            j2 = store.create_job(js.GENERATE_FROM_TEXT, {
                "engine": "yue2", "backbone": STOCK, "style": "folk ballad",
                "lyrics": "[verse]\nHello again\n", "duration_s": 30, "variants": 1, "seed": 8,
                "adapters": [{"name": "voice-v1", "music": 0.8, "sound": 0.2}],
            })
            runner.wake()
            j2 = await _wait_done(store, j2["id"])
            assert j2["state"] == js.REVIEW, j2.get("state_reason")

            # 3. Plain job with no adapter -> must restart server with no LoRA options.
            j3 = store.create_job(js.GENERATE_FROM_TEXT, {
                "engine": "yue2", "backbone": STOCK, "style": "folk ballad",
                "lyrics": "[verse]\nPlain song\n", "duration_s": 30, "variants": 1, "seed": 9,
            })
            runner.wake()
            j3 = await _wait_done(store, j3["id"])
            assert j3["state"] == js.REVIEW, j3.get("state_reason")
        finally:
            await runner.stop()
            await ac_engine.stop("ui_stop")

    asyncio.run(scenario())

    all_starts = starts(rec)
    assert len(all_starts) == 3
    s1 = all_starts[0]["config"]["models"][0]["session_options"]
    assert s1["yue2.ar_lora"].endswith("voice-v1-music.safetensors") and s1["yue2.ar_lora_scale"] == "0.4"
    assert s1["yue2.nar_lora"].endswith("voice-v1-sound.safetensors") and s1["yue2.nar_lora_scale"] == "0.3"

    s2 = all_starts[1]["config"]["models"][0]["session_options"]
    assert s2["yue2.ar_lora_scale"] == "0.8" and s2["yue2.nar_lora_scale"] == "0.2"

    s3 = all_starts[2]["config"]["models"][0]["session_options"]
    assert "yue2.ar_lora" not in s3 and "yue2.nar_lora" not in s3

    # Provenance checks on j1.
    out_dir = runner.generated_root / j1_holder["id"]
    [prov] = [json.loads(p.read_text(encoding="utf-8")) for p in out_dir.glob("*_v1.json")]
    assert len(prov["adapters"]) == 1
    assert prov["adapters"][0]["name"] == "voice-v1"
    assert prov["adapters"][0]["music"]["scale"] == 0.4
    assert prov["adapters"][0]["sound"]["scale"] == 0.3
    assert prov["adapters"][0]["music"]["sha256"].startswith("sha256:")
    assert prov["licence"]["non_commercial"] is True
    assert str(tmp_path) not in json.dumps(prov)
    assert "C:\\" not in json.dumps(prov)


def test_instrumental_adapter_sends_tag_and_falls_back_when_missing_or_bad(tmp_path, monkeypatch):
    home, rec, ac_engine, caps, store, runner, _library = _rig(
        tmp_path, monkeypatch, with_ace=True, inst_name="test-inst")
    loras = home / "models" / "music" / "yue2" / "loras"
    inst_path = _write_adapter(loras, "test-inst.safetensors", ["layers.0.self_attn.q_proj.lora_A.weight"], name="test-inst")

    async def scenario():
        runner.start()
        try:
            # 1. Offered instrumental adapter runs on audio.cpp with `[instrumental]` lyrics.
            params1, choice1 = caps.choose_engine(js.GENERATE_FROM_TEXT, {
                "engine": "yue2", "backbone": STOCK, "style": "ambient piano",
                "lyrics": None, "duration_s": 30, "variants": 1, "seed": 11,
            }, at="test")
            assert choice1 and choice1["rule"] == "instrumental" and choice1["engine"] == "yue2"
            j1 = store.create_job(js.GENERATE_FROM_TEXT, {
                "engine": "yue2", "backbone": STOCK, "style": "ambient piano",
                "lyrics": None, "duration_s": 30, "variants": 1, "seed": 11,
            })
            j1 = await _wait_done(store, j1["id"])
            assert j1["state"] == js.REVIEW, j1.get("state_reason")

            # 2. Remove adapter file before runner picks up j2 -> pre-card fallback to ACE-Step.
            await runner.stop()
            j2 = store.create_job(js.GENERATE_FROM_TEXT, {
                "engine": "yue2", "backbone": STOCK, "style": "ambient piano",
                "lyrics": None, "duration_s": 30, "variants": 1, "seed": 12,
            })
            inst_path.unlink()
            runner.start()
            j2 = await _wait_done(store, j2["id"])
            assert j2["state"] == js.REVIEW, j2.get("state_reason")
            assert j2["params"]["engine"] == "acestep"
            assert j2["engine_choice"]["fell_back"] is not None

            # 3. Restore adapter and restart child with FAKE_AUDIOCPP_BAD_LORA -> HTTP 500 -> invalid_adapter -> fallback.
            await runner.stop()
            await ac_engine.stop("ui_stop")
            _write_adapter(loras, "test-inst.safetensors", ["layers.0.self_attn.q_proj.lora_A.weight"], name="test-inst")
            monkeypatch.setenv("FAKE_AUDIOCPP_BAD_LORA", "yue2.ar_lora")
            j3 = store.create_job(js.GENERATE_FROM_TEXT, {
                "engine": "yue2", "backbone": STOCK, "style": "ambient piano",
                "lyrics": None, "duration_s": 30, "variants": 1, "seed": 13,
            })
            runner.start()
            j3 = await _wait_done(store, j3["id"])
            assert j3["state"] == js.REVIEW, j3.get("state_reason")
            assert j3["params"]["engine"] == "acestep"
            assert j3["engine_choice"]["fell_back"] is not None
        finally:
            await runner.stop()
            await ac_engine.stop("ui_stop")

    asyncio.run(scenario())

    runs = _recorded(rec, "tasks-run")
    first_yue2_run = next(r for r in runs if r.get("model") == "yue2-stock")
    assert first_yue2_run["request"]["lyrics"] == y2.INSTRUMENTAL_LYRICS


def test_yue2_audiocpp_fallback_uses_distinct_ace_step_payload_names(tmp_path, monkeypatch):
    home, rec, ac_engine, _caps, store, runner, _library = _rig(
        tmp_path, monkeypatch, with_ace=True, inst_name="test-inst")
    loras = home / "models" / "music" / "yue2" / "loras"
    inst_path = _write_adapter(loras, "test-inst.safetensors", ["layers.0.self_attn.q_proj.lora_A.weight"], name="test-inst")

    async def scenario():
        runner.start()
        try:
            # Case A: mid-run fallback after YuE2 already wrote run.v1/v2.request.json on audio.cpp.
            monkeypatch.setenv("FAKE_AUDIOCPP_BAD_LORA", "yue2.ar_lora")
            j_mid = store.create_job(js.GENERATE_FROM_TEXT, {
                "engine": "yue2", "backbone": STOCK, "style": "ambient piano",
                "lyrics": None, "duration_s": 30, "variants": 2, "seed": 21,
            })
            j_mid = await _wait_done(store, j_mid["id"])
            assert j_mid["state"] == js.REVIEW, j_mid.get("state_reason")
            mid_names = {p["name"] for p in j_mid["payloads"]}
            assert {"run.v1.request.json", "run.v2.request.json",
                    "run.ace_step.v1.request.json", "run.ace_step.v2.request.json"} <= mid_names
            mid_takes = store.list_takes(j_mid["id"])
            assert [t["engine"] for t in mid_takes] == ["audio.cpp", "audio.cpp"]
            assert [t["payload"] for t in mid_takes] == [
                "run.ace_step.v1.request.json", "run.ace_step.v2.request.json",
            ]
            out_mid = home / "music" / "generated" / j_mid["id"]
            for sidecar_path in sorted(out_mid.glob("*.json")):
                side = json.loads(sidecar_path.read_text(encoding="utf-8"))
                assert set(side["payloads"]) == {"run.ace_step.v1.request.json", "run.ace_step.v2.request.json"}

            # Case B (neighbour): pre-card fallback before YuE2 writes run.v1.request.json.
            await runner.stop()
            await ac_engine.stop("ui_stop")
            monkeypatch.delenv("FAKE_AUDIOCPP_BAD_LORA", raising=False)
            j_pre = store.create_job(js.GENERATE_FROM_TEXT, {
                "engine": "yue2", "backbone": STOCK, "style": "ambient piano",
                "lyrics": None, "duration_s": 30, "variants": 1, "seed": 22,
            })
            inst_path.unlink()
            runner.start()
            j_pre = await _wait_done(store, j_pre["id"])
            assert j_pre["state"] == js.REVIEW, j_pre.get("state_reason")
            pre_names = {p["name"] for p in j_pre["payloads"]}
            assert "run.v1.request.json" in pre_names
            assert not any(n.startswith("run.ace_step.") for n in pre_names)
            [pre_take] = store.list_takes(j_pre["id"])
            assert pre_take["payload"] == "run.v1.request.json"
            out_pre = home / "music" / "generated" / j_pre["id"]
            pre_side = json.loads(next(out_pre.glob("*.json")).read_text(encoding="utf-8"))
            assert set(pre_side["payloads"]) == {"run.v1.request.json"}
        finally:
            await runner.stop()
            await ac_engine.stop("ui_stop")

    asyncio.run(scenario())

    runs = _recorded(rec, "tasks-run")
    ace_runs = [r for r in runs if r.get("model") == "ace_step"]
    assert len(ace_runs) == 3
    assert [r["request"]["seed"] for r in ace_runs] == [21, 22, 22]


# -- 4. capabilities.py -------------------------------------------------------------------------


def test_capabilities_form_info_check_params_and_runs_on(tmp_path, monkeypatch):
    home = tmp_path / "dpc"
    install_binary(home)
    loras = home / "models" / "music" / "yue2" / "loras"
    _write_adapter(loras, "ar-a.safetensors", ["layers.0.self_attn.q_proj.lora_A.weight"], name="ar-a")
    _write_adapter(loras, "ar-b.safetensors", ["layers.0.self_attn.q_proj.lora_A.weight"], name="ar-b")
    _write_adapter(loras, "nar-a.safetensors", ["diffusion_model.layers.0.mlp.down_proj.lora_A.weight"], name="nar-a")
    _stock_package(ac.default_models_dir(home), monkeypatch)
    engine = make_engine(home, {"yue2_instrumental_adapter": "ar-a"})
    caps = MusicCapabilities(engines={
        ac.KEY: engine,
        js.ENGINE_YUE2: lambda: EngineStatus(state="not_installed", reason="absent"),
        js.ENGINE_ACESTEP: lambda: EngineStatus(state="not_installed", reason="absent"),
    }, ffmpeg_probe=lambda: True)

    info = caps._form_info(js.ENGINE_YUE2)
    assert {a["name"] for a in info["adapters"]} == {"ar-a", "ar-b", "nar-a"}
    assert info["purpose_adapters"]["instrumental"]["offered"] is True
    assert info["purpose_adapters"]["instrumental"]["adapter"] == "ar-a"

    # 1 AR + 1 NAR passes check_params.
    caps.check_params(js.GENERATE_FROM_TEXT, {
        "engine": "yue2", "backbone": STOCK,
        "adapters": [{"name": "ar-a", "music": 1.0}, {"name": "nar-a", "sound": 0.5}],
    })
    # 2 AR refused.
    with pytest.raises(js.ParamsError) as err:
        caps.check_params(js.GENERATE_FROM_TEXT, {
            "engine": "yue2", "backbone": STOCK,
            "adapters": [{"name": "ar-a"}, {"name": "ar-b"}],
        })
    assert err.value.field == "adapters"

    # runs_on_with_adapter points to audio.cpp now.
    rep = caps.report()["engines"]["yue2"]
    assert rep["runs_on_with_adapter"]["engine"] == js.RUNS_ON_AUDIOCPP
    assert "1 AR + 1 NAR" in rep["runs_on_with_adapter"]["reason"]


def test_a_two_half_adapter_is_split_with_its_tensor_bytes_unchanged_and_cached_by_source_hash(tmp_path, monkeypatch):
    import hashlib
    import os
    import shutil
    home = tmp_path / "dpc"
    install_binary(home)
    _stock_package(ac.default_models_dir(home), monkeypatch)
    models = home / "models" / "music" / "yue2"
    name = "voice-ru-m-bass-82"
    source = _write_adapter(
        models / "loras" / "ruach-voices" / "voices",
        f"{name}-e029.safetensors",
        [f"text_encoders.layers.{i}.lora_A.weight" for i in range(2)]
        + [f"diffusion_model.layers.{i}.lora_A.weight" for i in range(3)],
        metadata={"rank": "16", "who": name},
        name=name,
    )
    entries = make_engine(home).prepare_yue2_adapters()
    split = models / "loras" / ".split-audiocpp"
    src_header, src_start = y2.read_safetensors_header(source)
    src_bytes = source.read_bytes()
    for half in ("music", "sound"):
        path = split / entries[name]["halves"][half]["file"]
        header, start = y2.read_safetensors_header(path)
        keys = [k for k in header if k != "__metadata__"]
        assert keys
        assert header["__metadata__"]["part"] == half and header["__metadata__"]["who"] == name
        data = path.read_bytes()
        for k in keys:
            src_key = k
            if half == "sound" and k not in src_header:
                # Remapped NAR key matches its original tensor bytes verbatim.
                src_key = next(
                    sk for sk in src_header
                    if sk != "__metadata__" and y2.remap_audiocpp_nar_key(sk) == k
                )
            a, b = header[k]["data_offsets"]
            sa, sb = src_header[src_key]["data_offsets"]
            assert data[start + a:start + b] == src_bytes[src_start + sa:src_start + sb]
        assert entries[name]["halves"][half]["sha256"] == "sha256:" + hashlib.sha256(data).hexdigest()
    assert entries[name]["source_sha256"] == "sha256:" + hashlib.sha256(src_bytes).hexdigest()
    manifest = json.loads((split / y2.SPLIT_MANIFEST).read_text(encoding="utf-8"))
    assert manifest["adapters"][name]["source_sha256"] == entries[name]["source_sha256"]

    music_file = split / entries[name]["halves"]["music"]["file"]
    before = music_file.stat().st_mtime_ns
    assert make_engine(home).prepare_yue2_adapters() == entries
    assert music_file.stat().st_mtime_ns == before

    keys = ["text_encoders.x.lora_A.weight", "diffusion_model.y.lora_A.weight", "diffusion_model.z.lora_B.weight"]
    source.write_bytes(safetensors_bytes(keys))
    os.utime(source, ns=(before + 10 ** 9, before + 10 ** 9))
    again = make_engine(home).prepare_yue2_adapters()
    assert again[name]["source_sha256"] != entries[name]["source_sha256"]
    assert again[name]["halves"]["sound"]["tensors"] == 2

    shutil.rmtree(source.parent)
    left = make_engine(home).prepare_yue2_adapters()
    assert name not in left and not music_file.exists()


def test_a_corrupt_adapter_is_skipped_with_its_reason_and_the_others_still_split(tmp_path, monkeypatch):
    home = tmp_path / "dpc"
    install_binary(home)
    _stock_package(ac.default_models_dir(home), monkeypatch)
    models = home / "models" / "music" / "yue2"
    voices = models / "loras" / "ruach-voices" / "voices"
    good_name, bad_name = "voice-good", "voice-bad"
    _write_adapter(voices, f"{good_name}-e029.safetensors", [
        "text_encoders.layers.0.lora_A.weight",
        "diffusion_model.layers.0.lora_A.weight",
    ], name=good_name)
    bad_dir = voices / bad_name
    bad_dir.mkdir(parents=True, exist_ok=True)
    hb = json.dumps({"text_encoders.x.lora_A.weight": 5, "diffusion_model.y.lora_A.weight": 7}).encode()
    hb += b" " * ((8 - len(hb) % 8) % 8)
    (bad_dir / f"{bad_name}-e029.safetensors").write_bytes(struct.pack("<Q", len(hb)) + hb + bytes(16))

    engine = make_engine(home)
    entries = engine.prepare_yue2_adapters()
    assert bad_name not in entries and good_name in entries
    assert bad_name in engine.skipped_yue2_adapters and engine.skipped_yue2_adapters[bad_name]
    assert not list((models / "loras" / ".split-audiocpp").glob(f"{bad_name}-*"))
