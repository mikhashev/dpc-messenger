"""ACE-STEP-RUNS-ON-ACESTEP-CPP-AND-ITS-AUDIO-CPP-ROUTES-ARE-UNCHECKED, fourth slice: a `cover` job on the engine
`acestep` runs ACE-Step's `cover` route on audio.cpp when the server and the package are here (the one rule,
`acestep_runs_on_audiocpp`), else on acestep.cpp's `cover` task as before. The source is the run's 48 kHz stereo WAV, the
caption, lyrics, language, cover strength, kept bpm/key/time signature and seed are acestep.cpp's own, one run per variant
at seed `seed + i`; the take is as long as the source and is titled, lined and recorded as a cover of it. Same style and a
song from a track's lyrics are not ACE-Step's any more (withdrawn, Mike's call, 2026-12-21): the door refuses them. The server is `_fake_audiocpp_server.py` (mode `ace_step`).
"""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from dpc_client_core.music import audiocpp as ac
from dpc_client_core.music import job_schemas as js
from dpc_client_core.music import provenance as mp_prov
from dpc_client_core.music import similar
from dpc_client_core.music.capabilities import EngineStatus, MusicCapabilities
from dpc_client_core.music.identity import MediaTools
from dpc_client_core.music.jobs import MusicJobError, MusicJobStore
from dpc_client_core.music.library import MusicLibrary
from dpc_client_core.music.qa import not_measured_record
from dpc_client_core.music.runner import MusicJobRunner
from tests._acestep_helpers import fake_flac, fake_loudness
from tests.test_a_region_edit_runs_on_audio_cpp_with_the_repaint_route_when_acestep_is_there import PyFfmpeg
from tests.test_a_song_from_a_library_track_is_a_cover_a_same_style_song_or_a_song_from_its_lyrics import (
    LINES, VERSION, fake_decoder, sidecar_of, write_base,
)
from tests.test_a_text_job_on_ace_music_runs_on_audio_cpp_one_request_per_variant import _recorded
from tests.test_ace_step_is_an_audio_cpp_package_pinned_registered_and_chosen_by_precision import _package
from tests.test_the_audio_cpp_server_is_started_by_dpc_and_unloads_its_model_when_it_lets_go_of_the_card import (
    fake_env, install_binary, make_engine, starts,
)

SOURCE_S = 6.0


# -- the body -------------------------------------------------------------------------------------------------------


def _params(**over):
    base = {"caption": "bossa nova, nylon guitar", "lyrics": LINES, "engine": "acestep", "variants": 2, "seed": 5,
            "cover_strength": 0.6, "duration_s": SOURCE_S, "lyrics_mode": "reuse"}
    return {**base, **over}


def test_the_cover_body_is_acestep_cpps_request_in_audio_cpps_fields():
    body = json.loads(similar.build_ace_step_cover_body(_params(keep={"bpm": 92, "key": "E minor", "timesig": "4"}), 5))
    assert body["model"] == "ace_step"
    assert body["request"] == {
        "text": "bossa nova, nylon guitar", "lyrics": "\n".join(LINES), "task_route": "cover", "language": "en",
        "seed": 5, "num_inference_steps": 8,
        "options": {"audio_cover_strength": 0.6, "bpm": 92, "keyscale": "E minor", "timesignature": "4"}}
    # What acestep.cpp is asked of the same job, field for field where the two engines have one.
    theirs = json.loads(similar.build_cover_body(_params(keep={"bpm": 92, "key": "E minor", "timesig": "4"}), 5))
    assert (theirs["caption"], theirs["lyrics"], theirs["seed"], theirs["inference_steps"]) == (
        body["request"]["text"], body["request"]["lyrics"], body["request"]["seed"],
        body["request"]["num_inference_steps"])
    assert (theirs["audio_cover_strength"], theirs["bpm"], theirs["keyscale"], theirs["timesignature"]) == (
        0.6, 92, "E minor", "4")


@pytest.mark.parametrize("params,language", [
    ({}, "en"),                                     # read from the lines, as acestep.cpp's cover does
    ({"vocal_language": "es"}, "es"),               # the person's choice
    ({"lyrics": ["[verse]", "Тихо падает снег на крыши домов", "И город спит, и я не сплю с тобой"]}, "ru"),
    ({"lyrics": None, "lyrics_mode": "none"}, "unknown"),     # an instrumental cover: no lyrics, language `unknown`
], ids=["read from English", "chosen", "read from Cyrillic", "instrumental"])
def test_the_language_and_the_empty_lyrics_follow_acestep_cpps_cover_rule(params, language):
    request = json.loads(similar.build_ace_step_cover_body(_params(**params), 1))["request"]
    assert request.get("language") == language
    assert request["lyrics"] == ("\n".join(params["lyrics"]) if params.get("lyrics") else
                                 ("\n".join(LINES) if "lyrics" not in params else ""))
    assert "duration_sec" not in request                        # the take is as long as the source
    theirs = json.loads(similar.build_cover_body(_params(**params), 1))
    assert theirs.get("vocal_language") == language and theirs["lyrics"] == request["lyrics"]


def test_a_kept_attribute_that_is_not_kept_sends_no_option_and_the_strength_alone_goes():
    request = json.loads(similar.build_ace_step_cover_body(_params(), 3))["request"]
    assert request["options"] == {"audio_cover_strength": 0.6}


# -- the run ------------------------------------------------------------------------------------------------------


def _caps(audio, cpp_state="stopped") -> MusicCapabilities:
    stopped = lambda: EngineStatus(state="stopped", reason="ok", supervised=True)  # noqa: E731
    cpp = lambda: EngineStatus(state=cpp_state, reason="the stand-in's own", supervised=True)  # noqa: E731
    return MusicCapabilities(engines={js.ENGINE_YUE2: stopped, js.ENGINE_ACESTEP: cpp, ac.KEY: audio},
                             ffmpeg_probe=lambda: True)


class CoverRig:
    def __init__(self, home, audio, monkeypatch, cpp_state="stopped"):
        self.home, self.audio = home, audio
        self.ffmpeg = PyFfmpeg()
        monkeypatch.setattr(MediaTools, "discover", classmethod(
            lambda cls, runner=None: MediaTools(ffmpeg="ffmpeg", ffprobe=None, runner=self.ffmpeg)))
        monkeypatch.setattr(mp_prov, "_DEVICE_CACHE", {"gpu": "Test GPU", "driver": "580.0", "source": "test"})
        self.store = MusicJobStore(home, capabilities=_caps(audio, cpp_state))
        self.store.open()
        self.library = MusicLibrary(home, tools=MediaTools(ffmpeg=None, ffprobe=None), save_delay_s=0.01)
        self.qa_asked = []
        self.runner = MusicJobRunner(
            self.store, {js.ENGINE_YUE2: SimpleNamespace(alive=lambda: False), ac.KEY: audio}, self._library,
            dpc_home=home, converter=fake_flac, engine_poll_s=0.05, loudness_meter=fake_loudness,
            qa_meter=lambda _p, **kw: self.qa_asked.append(kw) or not_measured_record(
                "test", requested_s=kw.get("requested_s"), length_mode=kw.get("length_mode")),
            control_decoder=fake_decoder, draw_seed=lambda: 777)

    async def _library(self):
        return self.library

    async def __aenter__(self):
        await self.library.open()
        return self

    async def __aexit__(self, *exc):
        await self.audio.shutdown()
        await self.library.stop()

    async def source(self, seconds=SOURCE_S):
        path = write_base(self.home / "music" / "Night Drive.wav", seconds)
        entry = await self.library.register_generated(str(path), job_id="job_" + "1" * 16,
                                                      lineage={"relation": "song_from_own_text", "variant": 1})
        return entry, path

    def propose(self, job_type, entry, params, seconds=SOURCE_S):
        source = {"kind": "local", "content_hash": entry["content_hash"], "duration_s": seconds, "title": "Night Drive"}
        return self.store.create_job(job_type, params, track_id=entry["id"], base_version_id=VERSION, source=source)


def _rig_at(tmp_path, monkeypatch, modes="ace_step", package=True, binary=True):
    rec = tmp_path / "rec"
    fake_env(monkeypatch, rec, modes)
    home = tmp_path / "dpc"
    if binary:
        install_binary(home)
    if package:
        _package(ac.default_models_dir(home), "bf16", monkeypatch)
    return rec, home, make_engine(home)


@pytest.mark.asyncio
async def test_a_cover_is_one_run_per_variant_on_the_source_and_becomes_a_cover_of_it(tmp_path, monkeypatch):
    rec, home, audio = _rig_at(tmp_path, monkeypatch)
    async with CoverRig(home, audio, monkeypatch) as rig:
        entry, base = await rig.source()
        before = base.read_bytes()
        job = rig.propose("cover", entry, {"caption": "bossa nova, nylon guitar", "lyrics": LINES, "engine": "acestep",
                                           "keep": {"bpm": 92}, "cover_strength": 0.6})
        assert job["state"] == js.QUEUED and job["params"]["duration_s"] == SOURCE_S
        await rig.runner.run_job(job["id"])
        done = rig.store.get_job(job["id"])
        assert done["state"] == js.REVIEW, done.get("state_reason")

        # The payloads: the song job's own, then one body per variant; no acestep.cpp `/synth` body.
        assert [p["name"] for p in done["payloads"]] == ["song.request.json", "run.v1.request.json", "run.v2.request.json"]
        [start] = starts(rec)
        assert [m["id"] for m in start["config"]["models"]] == ["ace_step"]
        runs = _recorded(rec, "tasks-run")
        assert [r["model"] for r in runs] == ["ace_step", "ace_step"]
        expected = {"text": "bossa nova, nylon guitar", "lyrics": "\n".join(LINES), "task_route": "cover",
                    "language": "en", "num_inference_steps": 8, "options": {"audio_cover_strength": 0.6, "bpm": 92}}
        assert [{k: v for k, v in r["request"].items() if k != "audio"} for r in runs] == [
            {**expected, "seed": 777}, {**expected, "seed": 778}]
        # The source, converted to the engine's 48 kHz stereo, was each run's audio, whole.
        assert all(r["_input_wav"] == {"rate": 48000, "channels": 2} for r in runs)
        assert all(r["_input_frames"] == int(SOURCE_S * 48000) for r in runs)
        song = json.loads(rig.store.read_payload(job["id"], "song.request.json"))
        assert song["relation"] == "cover of" and song["source"]["library_track_id"] == entry["id"]
        assert song["source_audio"]["frames"] == int(SOURCE_S * 48000)

        takes = rig.store.list_takes(job["id"])
        assert [t["variant"] for t in takes] == [1, 2]
        for i, take in enumerate(takes):
            assert take["kind"] == "new_track" and take["source_track_id"] == entry["id"]
            assert take["title"] == f"Cover of Night Drive (v{i + 1})" and take["engine"] == "audio.cpp"
            assert (take["seed"], take["synth_batch_size"], take["synth_batch_index"]) == (777 + i, 1, 0)
            assert take["payload"] == f"run.v{i + 1}.request.json"
            assert take["file"]["duration_s"] == pytest.approx(SOURCE_S)
            lineage = rig.library.get_entry(take["library_track_id"])["source"]["lineage"]
            assert lineage["relation"] == "cover of" and lineage["source_track_id"] == entry["id"]
            assert lineage["source_name"] == "Night Drive" and lineage["engine"] == "audio.cpp"
            side = sidecar_of(take)
            assert side["relation"] == "cover of" and side["task_type"] == "cover" and side["engine"] == "audio.cpp"
            assert side["parents"][0]["library_track_id"] == entry["id"] and side["parents"][0]["role"] == "source"
            assert (side["seed"], side["variant_seed"], side["inference_steps"]) == (777, 777 + i, 8)
            assert side["caption_sent"] == "bossa nova, nylon guitar" and side["lyrics"] == "\n".join(LINES)
            assert side["song"]["kept"] == ["melody", "lyrics"] and side["song"]["cover_strength"] == 0.6
            model = side["models"][0]
            assert model["file"] == "ace-step-1.5-turbo-bf16.gguf" and model["licence"] == "mit"
            roles = [(c["role"], c["licence"]) for c in side["licence"]["components"]]
            assert roles[0] == ("engine", "apache-2.0") and ("weights", "mit") in roles and roles[-1][0] == "parent"
            assert "song.request.json" in side["payloads"] and f"run.v{i + 1}.request.json" in side["payloads"]
            assert str(tmp_path) not in json.dumps(side) and tmp_path.name not in json.dumps(side)
        # QA judges each take against the source's length (mode `same`), as an acestep.cpp cover is judged.
        assert len(rig.qa_asked) == 2 and {q["length_mode"] for q in rig.qa_asked} == {"same"}
        assert all(q["requested_s"] == pytest.approx(SOURCE_S) for q in rig.qa_asked)
        assert base.read_bytes() == before                                  # the source never changes
        assert not list((rig.runner.generated_root / job["id"]).glob("*.part"))


@pytest.mark.asyncio
async def test_an_instrumental_cover_sends_no_lyrics_and_unknown(tmp_path, monkeypatch):
    rec, home, audio = _rig_at(tmp_path, monkeypatch)
    async with CoverRig(home, audio, monkeypatch) as rig:
        entry, _base = await rig.source()
        job = rig.propose("cover", entry, {"caption": "punk", "lyrics_mode": "none", "engine": "acestep", "variants": 1})
        await rig.runner.run_job(job["id"])
        assert rig.store.get_job(job["id"])["state"] == js.REVIEW
        [run] = _recorded(rec, "tasks-run")
        assert run["request"]["lyrics"] == "" and run["request"]["language"] == "unknown"


@pytest.mark.asyncio
async def test_a_run_the_server_refuses_fails_the_cover_with_its_message(tmp_path, monkeypatch):
    rec, home, audio = _rig_at(tmp_path, monkeypatch, modes="ace_step,fail_run")
    async with CoverRig(home, audio, monkeypatch) as rig:
        entry, _base = await rig.source()
        job = rig.propose("cover", entry, {"caption": "punk", "lyrics": LINES, "engine": "acestep", "variants": 1})
        await rig.runner.run_job(job["id"])
        failed = rig.store.get_job(job["id"])
        assert failed["state"] == js.FAILED and "invalid_request_error" in failed["state_reason"]
        assert rig.store.list_takes(job["id"]) == []


@pytest.mark.asyncio
async def test_a_package_that_differs_from_its_pin_fails_the_cover_before_the_start(tmp_path, monkeypatch):
    rec, home, audio = _rig_at(tmp_path, monkeypatch)
    path = ac.default_models_dir(home) / ac.ACE_STEP_PRECISIONS["bf16"].package
    path.write_bytes(b"X" * len(path.read_bytes()))
    async with CoverRig(home, audio, monkeypatch) as rig:
        entry, _base = await rig.source()
        job = rig.propose("cover", entry, {"caption": "punk", "lyrics": LINES, "engine": "acestep", "variants": 1})
        await rig.runner.run_job(job["id"])
        failed = rig.store.get_job(job["id"])
        assert failed["state"] == js.FAILED and starts(rec) == [] and rig.store.list_takes(job["id"]) == []
        assert "differs from the one DPC pins" in failed["state_reason"] and str(tmp_path) not in failed["state_reason"]


@pytest.mark.asyncio
@pytest.mark.parametrize("job_type,params", [
    ("generate_similar", {"caption": "synthwave", "engine": "acestep", "variants": 1, "duration_s": 20}),
    ("generate_from_lyrics", {"caption": "synthwave", "engine": "acestep", "variants": 1, "duration_s": 20,
                              "lyrics": LINES}),
], ids=["same style", "from lyrics"])
async def test_same_style_and_a_song_from_the_lyrics_are_refused_on_acestep_with_the_reason_whoever_is_here(
        tmp_path, monkeypatch, job_type, params):
    rec, home, audio = _rig_at(tmp_path, monkeypatch)
    for cpp_state in ("not_installed", "stopped"):      # acestep.cpp missing, and acestep.cpp there: the same answer
        async with CoverRig(home, audio, monkeypatch, cpp_state=cpp_state) as rig:
            entry, _base = await rig.source()
            with pytest.raises(MusicJobError) as err:
                rig.propose(job_type, entry, params)
            assert err.value.code == "invalid_params" and err.value.field == "engine"
            assert "no longer makes a same-style song or a song from a track's lyrics" in err.value.message
            assert "YuE2 makes them" in err.value.message
            assert rig.store.list_jobs() == []
    assert starts(rec) == []


@pytest.mark.asyncio
async def test_without_the_package_the_cover_is_judged_on_acestep_cpp_and_refused_when_that_is_missing_too(
        tmp_path, monkeypatch):
    rec, home, audio = _rig_at(tmp_path, monkeypatch, package=False)
    async with CoverRig(home, audio, monkeypatch, cpp_state="not_installed") as rig:
        entry, _base = await rig.source()
        job = rig.propose("cover", entry, {"caption": "punk", "lyrics": LINES, "engine": "acestep"})
        assert job["state"] == js.UNSUPPORTED
        assert job["state_reason"].startswith("acestep.cpp: ") and "has no ACE-Step 1.5 Turbo package" in job["state_reason"]
        assert str(tmp_path) not in job["state_reason"] and tmp_path.name not in job["state_reason"]
