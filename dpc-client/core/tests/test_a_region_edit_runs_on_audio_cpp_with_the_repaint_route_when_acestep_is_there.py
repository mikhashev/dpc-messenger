"""ACE-STEP-RUNS-ON-ACESTEP-CPP-AND-ITS-AUDIO-CPP-ROUTES-ARE-UNCHECKED, third slice: `regenerate_region` and `fix_seam`
run ACE-Step's `repaint` route on audio.cpp when the server and the package are here (`acestep_runs_on_audiocpp`, the one
rule), else on acestep.cpp as before. The control (48 kHz stereo) is the run's source, the engine window is the same
25 Hz window acestep.cpp gets (`repaint_start`, `repaint_end`), each take is its own run at seed `seed + i`, and every
answer is spliced into the control as acestep.cpp's are. `remove_region` needs no engine. The server is
`_fake_audiocpp_server.py` (mode `ace_step`), ffmpeg a pure-Python stand-in.
"""

import json
import subprocess
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest

from dpc_client_core.music import audiocpp as ac
from dpc_client_core.music import job_schemas as js
from dpc_client_core.music import provenance as mp_prov
from dpc_client_core.music import region_edit as re_
from dpc_client_core.music.capabilities import EngineStatus, MusicCapabilities
from dpc_client_core.music.identity import MediaTools
from dpc_client_core.music.jobs import MusicJobStore
from dpc_client_core.music.library import MusicLibrary
from dpc_client_core.music.runner import MusicJobRunner, build_ace_step_repaint_body
from tests._acestep_helpers import fake_loudness
from tests.test_a_region_edit_runs_through_the_runner_into_sibling_takes_with_a_seam_report import (
    DONE, RATE, Keep, edit_qa, fake_decoder, sha, sidecar_of, write_base,
)
from tests.test_a_text_job_on_ace_music_runs_on_audio_cpp_one_request_per_variant import _recorded
from tests.test_ace_step_is_an_audio_cpp_package_pinned_registered_and_chosen_by_precision import _package
from tests.test_the_audio_cpp_server_is_started_by_dpc_and_unloads_its_model_when_it_lets_go_of_the_card import (
    fake_env, install_binary, make_engine, starts,
)

VERSION = "ver_" + "0" * 16


class PyFfmpeg:
    """ffmpeg as the engine's input conversion calls it, in Python: the control (already 48 kHz stereo) as a 16-bit WAV."""

    def __init__(self):
        self.calls = []

    def __call__(self, cmd, *, timeout):
        self.calls.append(list(cmd))
        pcm = re_.read_pcm(Path(cmd[cmd.index("-i") + 1]))
        assert (int(cmd[cmd.index("-ar") + 1]), int(cmd[cmd.index("-ac") + 1])) == (pcm.rate, pcm.channels)
        ints = (pcm.data * 32767).round().astype("<i2")
        with wave.open(cmd[-1], "wb") as w:
            w.setnchannels(pcm.channels)
            w.setsampwidth(2)
            w.setframerate(pcm.rate)
            w.writeframes(ints.tobytes())
        return subprocess.CompletedProcess(cmd, 0, b"", b"")


def _caps(audio, cpp_state="stopped") -> MusicCapabilities:
    stopped = lambda: EngineStatus(state="stopped", reason="ok", supervised=True)  # noqa: E731
    cpp = lambda: EngineStatus(state=cpp_state, reason="the stand-in's own", supervised=True)  # noqa: E731
    return MusicCapabilities(engines={js.ENGINE_YUE2: stopped, js.ENGINE_ACESTEP: cpp, ac.KEY: audio},
                             ffmpeg_probe=lambda: True)


class AudioEditRig:
    """A job store, a library and a runner over one temp DPC home, with audio.cpp as the repaint engine."""

    def __init__(self, home: Path, audio, monkeypatch, cpp_state="stopped"):
        self.home, self.audio = home, audio
        self.ffmpeg = PyFfmpeg()
        monkeypatch.setattr(MediaTools, "discover", classmethod(
            lambda cls, runner=None: MediaTools(ffmpeg="ffmpeg", ffprobe=None, runner=self.ffmpeg)))
        monkeypatch.setattr(mp_prov, "_DEVICE_CACHE", {"gpu": "Test GPU", "driver": "580.0", "source": "test"})
        self.store = MusicJobStore(home, capabilities=_caps(audio, cpp_state))
        self.store.open()
        self.library = MusicLibrary(home, tools=MediaTools(ffmpeg=None, ffprobe=None), save_delay_s=0.01)
        self.qa_calls = []
        self.keep = Keep(home / "kept-wavs")
        self.runner = MusicJobRunner(
            self.store, {js.ENGINE_YUE2: SimpleNamespace(alive=lambda: False), ac.KEY: audio}, self._library,
            dpc_home=home, converter=self.keep, engine_poll_s=0.05, loudness_meter=fake_loudness,
            qa_meter=edit_qa(self.qa_calls), control_decoder=fake_decoder, draw_seed=lambda: 4242)

    async def _library(self):
        return self.library

    async def __aenter__(self):
        await self.library.open()
        return self

    async def __aexit__(self, *exc):
        await self.audio.shutdown()
        await self.library.stop()

    async def base(self, seconds=6.0):
        path = write_base(self.home / "music" / "Night Drive.wav", seconds)
        entry = await self.library.register_generated(str(path), job_id="job_" + "1" * 16,
                                                      lineage={"relation": "song_from_own_text", "variant": 1})
        return entry, path

    def propose(self, entry, action, region, params=None, seconds=6.0):
        source = {"kind": "local", "content_hash": entry["content_hash"], "duration_s": seconds}
        return self.store.create_job("edit", params or {}, track_id=entry["id"], base_version_id=VERSION,
                                     comment_id="cmt_" + "a" * 16, action=action, region=region,
                                     prompt="the vocal cracks", source=source)


def _rig_at(tmp_path, monkeypatch, modes="ace_step", package=True, binary=True, precision="bf16"):
    rec = tmp_path / "rec"
    fake_env(monkeypatch, rec, modes)
    home = tmp_path / "dpc"
    if binary:
        install_binary(home)
    if package:
        _package(ac.default_models_dir(home), precision, monkeypatch)
    return rec, home, make_engine(home)


# -- the run -------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_regenerate_makes_two_takes_each_from_its_own_repaint_run_spliced_into_the_control(tmp_path, monkeypatch):
    rec, home, audio = _rig_at(tmp_path, monkeypatch)
    async with AudioEditRig(home, audio, monkeypatch) as rig:
        entry, base = await rig.base()
        before = sha(base)
        job = rig.propose(entry, "regenerate_region", {"t_start": 2.0, "t_end": 4.0},
                          {"caption": "synthwave, warm pads", "lyrics": "[verse]\nnight drive"})
        assert job["state"] == js.QUEUED and job["params"]["takes"] == 2
        # The job's own engine word is the spec's `acestep:repaint` whichever engine runs it; the take's names the one that did.
        assert job["params"]["engine"] == "acestep:repaint"
        assert await rig.runner.acestep_runs_on_audiocpp(job) is True
        await rig.runner.run_job(job["id"])
        done = rig.store.get_job(job["id"])
        assert done["state"] == js.REVIEW, done.get("state_reason")
        assert sha(base) == before                                       # the base is never touched

        # The payloads: the edit request, then one repaint body per take, all written before the run.
        assert [p["name"] for p in done["payloads"]] == ["edit.request.json", "run.v1.request.json", "run.v2.request.json"]
        edit_req = json.loads(rig.store.read_payload(job["id"], "edit.request.json"))
        window = re_.EngineWindow.from_dict(edit_req["engine_window"])
        [start] = starts(rec)
        [load] = [m for m in start["config"]["models"] if m["id"] == "ace_step"]
        assert (load["family"], load["task"]) == ("ace_step", "gen")
        runs = _recorded(rec, "tasks-run")
        assert [r["model"] for r in runs] == ["ace_step", "ace_step"]
        base_request = {"text": "synthwave, warm pads", "lyrics": "[verse]\nnight drive", "task_route": "repaint",
                        "repaint_start": window.sent_start_s, "repaint_end": window.sent_end_s,
                        "num_inference_steps": 8}
        # `audio` is the converted control's path, added when each run is made; the stored body holds the rest.
        assert [{k: v for k, v in r["request"].items() if k != "audio"} for r in runs] == [
            {**base_request, "seed": 4242}, {**base_request, "seed": 4243}]
        assert all(Path(r["request"]["audio"]).name.startswith("input-") for r in runs)
        # The window is on the engine's 25 Hz grid, as acestep.cpp's: frames 50 to 100 for 2.0 to 4.0 s.
        assert (int(window.sent_start_s * 25), int(window.sent_end_s * 25)) == (50, 100)
        # The control, converted to the engine's 48 kHz stereo, was the source of each run.
        assert all(r["_input_wav"] == {"rate": 48000, "channels": 2} for r in runs)
        assert len([c for c in rig.ffmpeg.calls if "-i" in c]) == 2     # (the other call asks ffmpeg its version)

        takes = rig.store.list_takes(job["id"])
        assert [t["variant"] for t in takes] == [1, 2]
        for i, take in enumerate(takes):
            assert take["kind"] == "edit" and take["track_id"] == entry["id"]
            assert take["engine"] == "audio.cpp" and take["payload"] == f"run.v{i + 1}.request.json"
            assert (take["seed"], take["synth_batch_size"], take["synth_batch_index"]) == (4242 + i, 1, 0)
            assert take["file"]["duration_s"] == pytest.approx(6.0)
            assert take["qa"]["seam_start_jump_db"] is not None
            assert take["qa_report"]["gates"]["length"]["status"] == "pass"
            side = sidecar_of(take)
            assert side["relation"] == "region_edit" and side["edit_action"] == "regenerate_region"
            assert side["engine"] == "audio.cpp" and side["task_type"] == "repaint"
            assert (side["seed"], side["variant_seed"]) == (4242, 4242 + i)
            assert (side["synth_batch_size"], side["synth_batch_index"]) == (1, 0)
            assert side["caption_sent"] == "synthwave, warm pads" and side["inference_steps"] == 8
            assert side["parents"][0]["library_track_id"] == entry["id"]
            model = side["models"][0]
            assert model["file"] == "ace-step-1.5-turbo-bf16.gguf" and model["licence"] == "mit"
            roles = {c["role"]: c["licence"] for c in side["licence"]["components"]}
            assert roles["engine"] == "apache-2.0" and roles["weights"] == "mit" and roles["parent"] == "unknown"
            assert side["edit"]["engine_raw_output"]["bits"] == 16 and side["edit"]["engine_window"] is not None
            assert str(tmp_path) not in json.dumps(side) and tmp_path.name not in json.dumps(side)
        assert all(c["length_mode"] == "same" and c["edit"]["zone"] == (2.0, 4.0) for c in rig.qa_calls)

        # The samples: the control outside the splice, the engine's samples inside (the stand-in's answer is its seed).
        a, b = (re_.read_pcm(w) for w in rig.keep.wavs)
        control = re_.read_pcm(base)
        assert a.frames == b.frames == control.frames
        assert abs(a.data[:RATE] - control.data[:RATE]).max() < 1e-4
        assert abs(a.data[5 * RATE:] - control.data[5 * RATE:]).max() < 1e-4
        inside = slice(int(2.5 * RATE), int(3.5 * RATE))
        assert abs(a.data[inside] - control.data[inside]).max() > 0.05
        assert not [p for p in (rig.runner.generated_root / job["id"]).glob("*.part")]
        assert not audio.alive() or audio.card_lease.granted


@pytest.mark.asyncio
async def test_fix_seam_takes_the_same_route_and_a_removal_starts_no_server(tmp_path, monkeypatch):
    rec, home, audio = _rig_at(tmp_path, monkeypatch)
    async with AudioEditRig(home, audio, monkeypatch) as rig:
        entry, _base = await rig.base()
        seam = rig.propose(entry, "fix_seam", {"t_start": 3.0, "t_end": 3.2}, {"caption": "synthwave"})
        await rig.runner.run_job(seam["id"])
        done = rig.store.get_job(seam["id"])
        assert done["state"] == js.REVIEW, done.get("state_reason")
        assert {r["request"]["task_route"] for r in _recorded(rec, "tasks-run")} == {"repaint"}
        assert done["params"]["takes"] == len(rig.store.list_takes(seam["id"]))
        runs_before = len(_recorded(rec, "tasks-run"))
        removal = rig.propose(entry, "remove_region", {"t_start": 1.0, "t_end": 2.0}, {})
        await rig.runner.run_job(removal["id"])
        assert rig.store.get_job(removal["id"])["state"] == js.REVIEW
        assert len(_recorded(rec, "tasks-run")) == runs_before and len(starts(rec)) == 1   # no new start, no run


@pytest.mark.asyncio
async def test_a_package_that_differs_from_its_pin_fails_the_edit_before_the_start(tmp_path, monkeypatch):
    rec, home, audio = _rig_at(tmp_path, monkeypatch)
    path = ac.default_models_dir(home) / ac.ACE_STEP_PRECISIONS["bf16"].package
    path.write_bytes(b"X" * len(path.read_bytes()))                    # the pinned size, other weights
    async with AudioEditRig(home, audio, monkeypatch) as rig:
        entry, _base = await rig.base()
        job = rig.propose(entry, "regenerate_region", {"t_start": 2.0, "t_end": 4.0}, {"caption": "x"})
        await rig.runner.run_job(job["id"])
        failed = rig.store.get_job(job["id"])
        assert failed["state"] == js.FAILED and starts(rec) == [] and rig.store.list_takes(job["id"]) == []
        assert failed["state_reason"].startswith("the ACE-Step 1.5 Turbo package (BF16) differs from the one DPC pins")
        assert str(tmp_path) not in failed["state_reason"] and tmp_path.name not in failed["state_reason"]


@pytest.mark.asyncio
async def test_a_run_the_server_refuses_fails_the_edit_with_its_message_and_keeps_no_take(tmp_path, monkeypatch):
    rec, home, audio = _rig_at(tmp_path, monkeypatch, modes="ace_step,fail_run")
    async with AudioEditRig(home, audio, monkeypatch) as rig:
        entry, _base = await rig.base()
        job = rig.propose(entry, "regenerate_region", {"t_start": 2.0, "t_end": 4.0}, {"caption": "x"})
        await rig.runner.run_job(job["id"])
        failed = rig.store.get_job(job["id"])
        assert failed["state"] == js.FAILED and "invalid_request_error" in failed["state_reason"]
        assert rig.store.list_takes(job["id"]) == []


@pytest.mark.asyncio
async def test_a_stored_body_with_a_broken_seed_refuses_the_edit_before_the_card(tmp_path, monkeypatch):
    rec, home, audio = _rig_at(tmp_path, monkeypatch)
    async with AudioEditRig(home, audio, monkeypatch) as rig:
        entry, _base = await rig.base()
        job = rig.propose(entry, "regenerate_region", {"t_start": 2.0, "t_end": 4.0}, {"caption": "x"})
        rig.store.write_payload(job["id"], "run.v1.request.json", b'{"model": "ace_step", "request": {"seed": "7"}}',
                                endpoint="/v1/tasks/run")
        await rig.runner.run_job(job["id"])
        refused = rig.store.get_job(job["id"])
        assert refused["state"] == js.UNSUPPORTED and "invalid seed" in refused["state_reason"]
        assert starts(rec) == []


@pytest.mark.asyncio
async def test_a_resumed_edit_keeps_the_bodies_already_on_disk_and_writes_only_the_missing_one(tmp_path, monkeypatch):
    rec, home, audio = _rig_at(tmp_path, monkeypatch)
    async with AudioEditRig(home, audio, monkeypatch) as rig:
        entry, _base = await rig.base()
        job = rig.propose(entry, "regenerate_region", {"t_start": 2.0, "t_end": 4.0}, {"caption": "x", "seed": 100})
        kept = json.dumps({"model": "ace_step", "request": {"text": "x", "lyrics": "", "task_route": "repaint",
                                                            "repaint_start": 2.002, "repaint_end": 4.002,
                                                            "seed": 100, "num_inference_steps": 8}}).encode("utf-8")
        rig.store.write_payload(job["id"], "run.v1.request.json", kept, endpoint="/v1/tasks/run")
        await rig.runner.run_job(job["id"])
        assert rig.store.get_job(job["id"])["state"] == js.REVIEW
        assert rig.store.read_payload(job["id"], "run.v1.request.json") == kept
        assert [r["request"]["seed"] for r in _recorded(rec, "tasks-run")] == [100, 101]


# -- the body ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("language", [None, "ru"])
def test_the_repaint_body_names_the_route_the_window_the_seed_and_the_steps(language):
    window = re_.engine_window((20.0, 35.0), 48000 * 60)
    body = json.loads(build_ace_step_repaint_body(caption="c", lyrics="l", window=window, seed=9,
                                                  vocal_language=language))
    assert body["model"] == "ace_step"
    assert body["request"] == {"text": "c", "lyrics": "l", "task_route": "repaint", "repaint_start": 20.002,
                               "repaint_end": 35.002, "seed": 9, "num_inference_steps": 8,
                               **({"language": language} if language else {})}
    assert (int(body["request"]["repaint_start"] * 25), int(body["request"]["repaint_end"] * 25)) == (500, 875)


# -- the door and the fallback --------------------------------------------------------------------------------------


def test_without_audio_cpps_package_the_edit_is_judged_on_acestep_cpp_and_names_both_when_neither_is_here(tmp_path,
                                                                                                         monkeypatch):
    _rec, home, audio = _rig_at(tmp_path, monkeypatch, package=False)
    caps = _caps(audio)
    assert caps.report()["actions"]["regenerate_region"]["status"] == "supported"
    assert "audio.cpp" not in caps.report()["actions"]["regenerate_region"]["reason"]    # acestep.cpp's own words
    neither = _caps(audio, cpp_state="not_installed")
    action = neither.report()["actions"]["regenerate_region"]
    assert action["status"] == "unsupported"
    assert "needs acestep.cpp or audio.cpp's ACE-Step" in action["reason"] and "has no ACE-Step 1.5 Turbo package" in action["reason"]
    assert str(tmp_path) not in json.dumps(neither.report()) and tmp_path.name not in json.dumps(neither.report())
    store = MusicJobStore(home, capabilities=neither)
    store.open()
    job = store.create_job("edit", {"caption": "x"}, track_id="trk_1", base_version_id=VERSION, action="regenerate_region",
                           comment_id="cmt_" + "a" * 16, region={"t_start": 2.0, "t_end": 4.0}, prompt="p",
                           source={"kind": "local", "content_hash": "sha256:" + "a" * 64, "duration_s": 6.0})
    assert job["state"] == js.UNSUPPORTED and "audio.cpp:" in job["state_reason"]
