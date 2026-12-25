"""Every generated song take is brought to one loudness, about -14 LUFS integrated under a -1 dBTP true-peak
ceiling, by one gain, before its file is hashed and registered (Mike, DPC Project team chat 876, 2026-12-19).
A region edit keeps its base track's level and a separated stem is left as it is.

The runner tests give the runner their own audio (`copy_range` is replaced, so the fake engine's 50 ms tone is
not what is stored) and a meter that reads the real samples: its "LUFS" is the RMS in dBFS and its true peak the
sample peak, both exact under a gain, which is what the rule needs. One test uses the real ffmpeg ebur128.
"""

import json
import math
import shutil
import wave
from pathlib import Path

import numpy as np
import pytest

from dpc_client_core.music import job_schemas as js
from dpc_client_core.music import region_edit as re_
from dpc_client_core.music import runner as runner_mod
from dpc_client_core.music import take_level
from dpc_client_core.music.identity import read_flac_streaminfo
from dpc_client_core.music.loudness import MEASURED_BY, ffmpeg_loudness_meter
from dpc_client_core.music.runner import ffmpeg_converter, pcm_md5_and_sha256, read_wav_info
from tests._acestep_helpers import Rig, free_env, from_text, install_fake_engine

HAVE_FFMPEG = shutil.which("ffmpeg") is not None
DONE = (js.REVIEW, js.FAILED, js.CANCELLED)
RATE = 48000


# -- audio and a meter ----------------------------------------------------------------------------


def _db(x: float) -> float:
    return 20.0 * math.log10(x)


def write_tone(path: Path, *, rms_db: float, peak_db: float = None, seconds: float = 3.0) -> Path:
    """A stereo 24-bit WAV: a 1 kHz tone at `rms_db` dBFS RMS; with `peak_db` one short spike makes the sample peak
    exactly that (a sine's own peak is 3 dB over its RMS)."""
    t = np.arange(int(seconds * RATE)) / RATE
    amp = 10 ** (rms_db / 20.0) * math.sqrt(2.0)
    data = (amp * np.sin(2 * np.pi * 1000.0 * t)).astype(np.float32)
    if peak_db is not None:
        data[RATE // 2] = np.float32(10 ** (peak_db / 20.0))
    stereo = np.stack([data, data], axis=1)
    re_.write_wav_s24(Path(path), [stereo], rate=RATE, channels=2)
    return Path(path)


def samples(path: Path) -> np.ndarray:
    return re_.read_pcm(Path(path)).data


def rms_db(path: Path) -> float:
    d = samples(path).astype(np.float64)
    return _db(float(np.sqrt(np.mean(d * d))))


def peak_db(path: Path) -> float:
    return _db(float(np.max(np.abs(samples(path)))))


def sample_meter(path: Path) -> dict:
    """The take's numbers from its samples (the staged FLAC is read through its WAV beside it)."""
    path = Path(path)
    wav = path.with_name(path.name.replace(".flac.part", ".wav.part"))
    return {"lufs_i": round(rms_db(wav), 2), "lra": 1.0, "true_peak_dbtp": round(peak_db(wav), 2),
            "measured_by": MEASURED_BY, "measured_at": "2026-12-19T00:00:00Z"}


@pytest.fixture
def home(tmp_path):
    h = tmp_path / "dpc"
    install_fake_engine(h)
    return h


async def run_take(home, monkeypatch, source: Path, *, meter=sample_meter, converter=None) -> dict:
    """One job through the runner whose engine bytes are `source`; the take, its sidecar and the staged numbers."""
    free_env(monkeypatch)
    real_copy = runner_mod.copy_range

    def give_audio(src, start, end, dest):
        real_copy(Path(source), 0, Path(source).stat().st_size, dest)
    monkeypatch.setattr(runner_mod, "copy_range", give_audio)
    kwargs = {"loudness_meter": meter}
    if converter is not None:
        kwargs["converter"] = converter
    async with Rig(home, **kwargs) as rig:
        job = rig.store.create_job("generate_from_text", from_text(variants=1))
        rig.runner.wake()
        job = await rig.wait_for(job["id"], DONE)
        assert job["state"] == js.REVIEW, job["state_reason"]
        take = rig.store.list_takes(job["id"])[0]
        flac = _uri_path(take["file"]["uri"])
        sidecar = json.loads(flac.with_suffix(".json").read_text(encoding="utf-8"))
        entry = None
        if take.get("library_track_id"):
            lib = await rig._library()
            entry = lib.get_entry(take["library_track_id"])
        return {"take": take, "flac": flac, "sidecar": sidecar, "entry": entry}


def _uri_path(uri: str) -> Path:
    from urllib.parse import unquote, urlparse
    p = unquote(urlparse(uri).path)
    return Path(p[1:] if len(p) > 2 and p[0] == "/" and p[2] == ":" else p)


def level_of(sidecar: dict) -> dict:
    return sidecar["dpc_postprocess"]["level"]


# -- the rule -------------------------------------------------------------------------------------


def test_the_gain_brings_a_quiet_take_up_and_a_loud_one_down():
    quiet = take_level.plan({"lufs_i": -28.7, "true_peak_dbtp": -20.0})
    assert quiet["applied"] and quiet["gain_db"] == pytest.approx(14.7, abs=0.01) and quiet["limited_by"] is None
    loud = take_level.plan({"lufs_i": -10.6, "true_peak_dbtp": -2.0})
    assert loud["applied"] and loud["gain_db"] == pytest.approx(-3.4, abs=0.02)
    assert quiet["target_lufs"] == -14.0 and quiet["ceiling_dbtp"] == -1.0


def test_the_quiet_yue2_cover_take_of_the_report_is_held_by_its_peak():
    # -28.7 LUFS with the peak at -13.5 dBFS: +12.45 dB is all the ceiling allows, so it ends near -16.3 LUFS
    said = take_level.plan({"lufs_i": -28.7, "true_peak_dbtp": -13.5})
    assert said["limited_by"] == "ceiling" and said["gain_db"] == pytest.approx(12.45, abs=0.01)


def test_the_ceiling_holds_a_peaky_take_below_the_target():
    peaky = take_level.plan({"lufs_i": -24.0, "true_peak_dbtp": -6.0})
    assert peaky["limited_by"] == "ceiling"
    assert peaky["applied"] and peaky["gain_db"] <= 5.0 - take_level.READING_MARGIN_DB
    assert -6.0 + peaky["gain_db"] <= -1.0
    # the neighbour: the same loudness with room to spare is not held
    assert take_level.plan({"lufs_i": -24.0, "true_peak_dbtp": -20.0})["limited_by"] is None


def test_a_take_it_cannot_judge_or_that_is_at_target_is_left_alone():
    for before, reason in ((None, "not_measured"),
                           ({"lufs_i": -70.0, "true_peak_dbtp": -10.0}, "silent_or_too_short"),
                           ({"lufs_i": -20.0, "true_peak_dbtp": None}, "no_true_peak"),
                           ({"lufs_i": -14.05, "true_peak_dbtp": -3.0}, "at_target"),
                           ({"lufs_i": -22.0, "true_peak_dbtp": -1.0}, "no_room_under_the_ceiling")):
        said = take_level.plan(before)
        assert said["applied"] is False and said["gain_db"] == 0.0 and said["reason"] == reason, before


def test_a_region_edit_and_a_separated_stem_are_exempt():
    assert take_level.is_exempt({"relation": "region_edit"})
    assert take_level.is_exempt({"relation": "vocal_separation", "stem": "vocals"})
    for lineage in ({"relation": "song_from_own_text"}, {"relation": "cover"}, {}, None):
        assert not take_level.is_exempt(lineage)


def test_apply_gain_scales_every_sample_and_writes_24_bit(tmp_path):
    src = write_tone(tmp_path / "a.wav", rms_db=-30.0)
    out = tmp_path / "b.wav"
    take_level.apply_gain(src, out, 6.0)
    assert read_wav_info(out).bits == 24
    assert np.allclose(samples(out), samples(src) * 10 ** (6.0 / 20.0), atol=2e-7)
    # the neighbour: a negative gain on a 16-bit source
    narrow = tmp_path / "n.wav"
    with wave.open(str(narrow), "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(RATE)
        w.writeframes((np.sin(np.arange(4800) / 7.0) * 20000).astype("<i2").tobytes())
    take_level.apply_gain(narrow, out, -6.0)
    assert peak_db(out) == pytest.approx(peak_db(narrow) - 6.0, abs=0.01)


# -- the runner -----------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_quiet_take_ends_at_about_minus_14_and_the_record_says_what_was_done(home, monkeypatch, tmp_path):
    src = write_tone(tmp_path / "quiet.wav", rms_db=-29.0, peak_db=-18.0)
    got = await run_take(home, monkeypatch, src)
    level = level_of(got["sidecar"])
    assert level["applied"] is True and level["limited_by"] is None
    assert level["before"]["lufs_i"] == pytest.approx(-29.0, abs=0.1)
    assert level["gain_db"] == pytest.approx(15.0, abs=0.1)
    assert level["after"]["lufs_i"] == pytest.approx(-14.0, abs=0.1)
    assert got["take"]["loudness"]["lufs_i"] == level["after"]["lufs_i"]      # the take's loudness is the final file's
    assert got["take"]["loudness"]["true_peak_dbtp"] <= -1.0
    assert got["take"]["qa"]["integrated_lufs"] == level["after"]["lufs_i"]


@pytest.mark.asyncio
async def test_a_loud_take_comes_down(home, monkeypatch, tmp_path):
    src = write_tone(tmp_path / "loud.wav", rms_db=-10.6, peak_db=-3.0)
    got = await run_take(home, monkeypatch, src)
    level = level_of(got["sidecar"])
    assert level["applied"] and level["gain_db"] == pytest.approx(-3.4, abs=0.1)
    assert got["take"]["loudness"]["lufs_i"] == pytest.approx(-14.0, abs=0.1)


@pytest.mark.asyncio
async def test_a_peaky_take_is_held_by_the_ceiling_and_the_record_says_so(home, monkeypatch, tmp_path):
    src = write_tone(tmp_path / "peaky.wav", rms_db=-29.0, peak_db=-6.0)
    got = await run_take(home, monkeypatch, src)
    level = level_of(got["sidecar"])
    assert level["applied"] and level["limited_by"] == "ceiling"
    assert level["after"]["lufs_i"] < -14.0 - 1.0                       # it did not reach the target
    assert got["take"]["loudness"]["true_peak_dbtp"] <= -1.0


@pytest.mark.asyncio
async def test_a_take_at_the_target_is_not_rewritten(home, monkeypatch, tmp_path):
    src = write_tone(tmp_path / "ok.wav", rms_db=-14.0, peak_db=-6.0)
    got = await run_take(home, monkeypatch, src)
    level = level_of(got["sidecar"])
    assert level["applied"] is False and level["reason"] == "at_target"
    assert got["sidecar"]["engine_output"]["pcm_md5"] == got["sidecar"]["output"]["pcm_md5"]


@pytest.mark.asyncio
async def test_the_hash_and_the_library_see_the_levelled_file(home, monkeypatch, tmp_path):
    src = write_tone(tmp_path / "quiet.wav", rms_db=-29.0, peak_db=-18.0)
    engine_md5, engine_sha = pcm_md5_and_sha256(src, read_wav_info(src))
    got = await run_take(home, monkeypatch, src)
    side = got["sidecar"]
    info = read_flac_streaminfo(got["flac"])
    assert side["output"]["pcm_md5"] == info.md5 != engine_md5
    assert got["take"]["file"]["content_hash"] == f"md5:{info.md5}"
    assert got["entry"]["content_hash"] == f"md5:{info.md5}"
    # the engine's own bytes stay named by engine_output
    assert side["engine_output"]["pcm_md5"] == engine_md5 and side["engine_output"]["sha256"] == engine_sha
    assert not list(got["flac"].parent.glob("*.part"))


@pytest.mark.asyncio
async def test_the_provenance_record_carries_the_level(home, monkeypatch, tmp_path):
    src = write_tone(tmp_path / "quiet.wav", rms_db=-29.0, peak_db=-18.0)
    got = await run_take(home, monkeypatch, src)
    assert got["sidecar"].get("schema") != runner_mod.SIDECAR_SCHEMA     # the full provenance record, not the subset
    level = level_of(got["sidecar"])
    assert set(level) >= {"applied", "target_lufs", "ceiling_dbtp", "before", "gain_db", "limited_by", "after"}
    assert level["target_lufs"] == take_level.TARGET_LUFS and level["ceiling_dbtp"] == take_level.TRUE_PEAK_CEILING_DBTP


@pytest.mark.asyncio
async def test_a_failed_measurement_leaves_the_take_as_the_engine_made_it(home, monkeypatch, tmp_path):
    src = write_tone(tmp_path / "quiet.wav", rms_db=-29.0)
    engine_md5, _ = pcm_md5_and_sha256(src, read_wav_info(src))

    def broken(path):
        raise RuntimeError("no meter")
    got = await run_take(home, monkeypatch, src, meter=broken)
    assert level_of(got["sidecar"])["applied"] is False and level_of(got["sidecar"])["reason"] == "not_measured"
    assert got["sidecar"]["output"]["pcm_md5"] == engine_md5


@pytest.mark.asyncio
@pytest.mark.parametrize("relation", ["region_edit", "vocal_separation"])
async def test_an_edit_and_a_stem_are_not_levelled(home, monkeypatch, tmp_path, relation):
    free_env(monkeypatch)
    src = write_tone(tmp_path / "quiet.wav", rms_db=-29.0, peak_db=-18.0)
    engine_md5, _ = pcm_md5_and_sha256(src, read_wav_info(src))
    calls = []

    def meter(path):
        calls.append(Path(path).name)
        return sample_meter(path)
    async with Rig(home, loudness_meter=meter) as rig:
        job = rig.store.create_job("generate_from_text", from_text(variants=1))
        rig.store.write_payload(job["id"], "lm.request.json", b"{}", endpoint="/lm")
        rig.store.start_job(job["id"])
        out_dir = home / "music" / "generated" / "x"
        out_dir.mkdir(parents=True)
        await rig.runner._store_take(
            job["id"], from_text(variants=1), out_dir, "edit", 1, src, 0, src.stat().st_size, latent_sha=None,
            artist="DPC", comment="c", tags={}, record={},
            take={"seed": 1, "synth_batch_size": 1, "synth_batch_index": 0, "payload": "lm.request.json", "engine": "acestep.cpp",
                  "lm_seed": None},
            lineage={"relation": relation, "variant": 1})
        side = json.loads((out_dir / "edit_v1.json").read_text(encoding="utf-8"))
        assert "level" not in side["dpc_postprocess"]
        assert side["output"]["pcm_md5"] == engine_md5
        assert calls == ["edit_v1.flac.part"]       # measured once, on the final FLAC only


# -- the real ffmpeg ------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.skipif(not HAVE_FFMPEG, reason="ffmpeg is not installed")
async def test_the_real_ebur128_reads_the_levelled_take_at_minus_14(home, monkeypatch, tmp_path):
    src = write_tone(tmp_path / "quiet.wav", rms_db=-33.0, peak_db=-26.0, seconds=6.0)
    got = await run_take(home, monkeypatch, src, meter=ffmpeg_loudness_meter(), converter=ffmpeg_converter())
    level = level_of(got["sidecar"])
    assert level["applied"] and level["before"]["lufs_i"] < -28.0
    assert got["take"]["loudness"]["lufs_i"] == pytest.approx(-14.0, abs=0.3)
    assert got["take"]["loudness"]["true_peak_dbtp"] <= -1.0
