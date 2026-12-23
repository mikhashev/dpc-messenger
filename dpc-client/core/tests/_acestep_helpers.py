"""Shared setup for the ACE-Step (on audio.cpp) engine and job runner tests: a fake install under a
temp DPC home, a supervisor that runs `_fake_audiocpp_server.py` in place of `audiocpp_server` (mode
`ace_step`), a pure-Python stand-in for the ffmpeg FLAC conversion, and a runner wired to a real job
store and library."""

import asyncio
import json
import stat
import struct
import sys
from pathlib import Path

from dpc_client_core.managers.local_engine_pin_fetcher import marker_path
from dpc_client_core.music import audiocpp as ac
from dpc_client_core.music import job_schemas as js
from dpc_client_core.music import qa as qa_module
from dpc_client_core.music.capabilities import EngineStatus, MusicCapabilities
from dpc_client_core.music.identity import MediaTools
from dpc_client_core.music.jobs import MusicJobStore
from dpc_client_core.music.library import MusicLibrary
from dpc_client_core.music.runner import MusicJobRunner, pcm_md5_and_sha256, read_wav_info

FAKE_SERVER = Path(__file__).with_name("_fake_audiocpp_server.py")
_TERMINAL_STATES = frozenset((js.REVIEW, js.FAILED, js.CANCELLED, js.UNSUPPORTED))
_MODE_MAP = {
    "slow_synth": "slow_run",
    "fail_synth": "fail_run",
    "exit_at_start": "exit_at_start",
}


class FakeAudioCppAceStepServer(ac.AudioCppServer):
    """The real audio.cpp supervisor, launching the fake server script with the real flags.
    Accepts tiny stand-in package files without mutating the global pin table."""

    def build_command(self, port):
        cmd = super().build_command(port)
        return [sys.executable, str(FAKE_SERVER), *cmd[1:]]

    def package_pin_problem(self, family, precision, backbone=None):
        return None


def install_fake_engine(home: Path, *, binary=True, models=True) -> None:
    if binary:
        exe = ac.default_binary(home)
        exe.parent.mkdir(parents=True, exist_ok=True)
        exe.write_bytes(b"fake audiocpp_server")
        exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
        marker_path(exe.parent).write_text(
            json.dumps({"tag": exe.parent.parent.name, "platform": exe.parent.name}),
            encoding="utf-8",
        )
    if models:
        pkg = ac.default_models_dir(home) / ac.ACE_STEP_PRECISIONS[ac.ACE_STEP_DEFAULT_PRECISION].package
        pkg.parent.mkdir(parents=True, exist_ok=True)
        pkg.write_bytes(b"fake ace-step package")


def make_engine(home: Path, *, settings=None, **kw) -> FakeAudioCppAceStepServer:
    values = {"audiocpp_port": "0", **(settings or {})}

    def get(section, key, fallback=None):
        return values.get(key, fallback)

    def config():
        return ac.read_config(get, home)

    return FakeAudioCppAceStepServer(config(), dpc_home=home, config_source=config, **kw)


def fake_flac(wav: Path, flac: Path, tags) -> None:
    """A FLAC header with the STREAMINFO a lossless encoder would write (no frames), for
    machines without ffmpeg."""
    info = read_wav_info(wav)
    md5, _ = pcm_md5_and_sha256(wav, info)
    frame = info.channels * ((info.bits + 7) // 8)
    total = info.data_size // frame
    packed = (info.sample_rate << 44) | ((info.channels - 1) << 41) | ((info.bits - 1) << 36) | total
    si = struct.pack(">HH", 4096, 4096) + (0).to_bytes(3, "big") * 2 + packed.to_bytes(8, "big") + bytes.fromhex(md5)
    flac.write_bytes(b"fLaC" + bytes([0x80]) + len(si).to_bytes(3, "big") + si)
    fake_flac.calls.append(dict(tags))


fake_flac.calls = []


def fake_loudness(flac: Path) -> dict:
    """A loudness record without ffmpeg: variant 1 reads -12.5 LUFS, the others -14.0."""
    lufs = -12.5 if flac.name.split(".")[0].endswith("_v1") else -14.0
    return {"lufs_i": lufs, "lra": 3.2, "true_peak_dbtp": -1.4, "measured_by": "ffmpeg ebur128",
            "measured_at": "2026-11-21T20:00:00Z"}


class Rig:
    """An audio.cpp engine (ACE-Step 1.5), a job store, a library and a runner over one temp DPC home."""

    def __init__(self, home: Path, *, converter=fake_flac, engine_settings=None, start_runner=True,
                 loudness_meter=fake_loudness, qa_meter=None):
        self.home = home
        self.engine = make_engine(home, settings=engine_settings)
        no_yue2 = lambda: EngineStatus(state="not_installed", reason="not installed in test", supervised=True)
        self.store = MusicJobStore(
            home,
            capabilities=MusicCapabilities(
                engines={js.ENGINE_YUE2: no_yue2, ac.KEY: self.engine},
                default_engine=js.ENGINE_ACESTEP,
            ),
        )
        self.store.open()
        self.library = MusicLibrary(home, tools=MediaTools(ffmpeg=None, ffprobe=None), save_delay_s=0.01)
        self.events = []
        self.runner = MusicJobRunner(
            self.store, {ac.KEY: self.engine}, self._library, dpc_home=home,
            converter=converter, on_job_change=self.events.append, card_poll_s=0.05, engine_poll_s=0.02,
            loudness_meter=loudness_meter, qa_meter=qa_meter or fake_qa)
        self._start_runner = start_runner

    async def _library(self):
        return self.library

    async def __aenter__(self):
        await self.library.open()
        if self._start_runner:
            self.runner.start()
        return self

    async def __aexit__(self, *exc):
        await self.runner.stop()
        await self.engine.shutdown()
        await self.library.stop()

    async def wait_for(self, job_id, states, timeout=60.0):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            job = self.store.get_job(job_id)
            if job["state"] in states:
                if job["state"] not in _TERMINAL_STATES or self.runner.current_job_id != job_id:
                    await asyncio.sleep(0)
                    return self.store.get_job(job_id)
            if loop.time() > deadline:
                raise AssertionError(f"job {job_id} is {job['state']} ({job.get('state_reason')}), not {states}")
            await asyncio.sleep(0.02)


async def wait_until(predicate, timeout=30.0, step=0.02):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(step)


def from_text(**over):
    """ACE-Step job params (yue2 is the default engine, so these name `acestep`)."""
    params = {"lyrics": "[verse]\nТысячи умов, один огонь\n", "style": "indie rock, warm guitars", "variants": 2,
              "duration_s": 30, "seed": 42, "engine": "acestep"}
    params.update(over)
    return params


def files_in(folder: Path):
    return sorted(p.name for p in folder.iterdir()) if folder.is_dir() else []


def free_env(monkeypatch, modes="", record=None):
    parts = ["ace_step"]
    for token in (m.strip() for m in modes.split(",") if m.strip()):
        mapped = _MODE_MAP.get(token, token)
        if mapped not in parts:
            parts.append(mapped)
    monkeypatch.setenv("FAKE_AUDIOCPP_MODE", ",".join(parts))
    if record is not None:
        monkeypatch.setenv("FAKE_AUDIOCPP_RECORD", str(record))
    else:
        monkeypatch.delenv("FAKE_AUDIOCPP_RECORD", raising=False)


def fake_qa(flac: Path, *, requested_s=None, length_mode="exact", duration_s=None, loudness=None, tool_version=None,
            same_tolerance_s=None) -> dict:
    """A stage-1 QA record without ffmpeg: every gate passes, the numbers are the fake loudness's."""
    gates = {name: qa_module._gate(js.GATE_PASS, "fake QA") for name in js.QA_GATES}
    loud = loudness or {}
    return qa_module.build_record(
        gates=gates,
        measurements={
            "duration_s": duration_s,
            "duration_requested_s": requested_s,
            "length_mode": length_mode,
            "length_delta_s": 0.0 if duration_s is not None and requested_s is not None else None,
            "max_silence_s": 0.0,
            "sample_rate": 48000,
            "channels": 2,
        },
        integrated_lufs=loud.get("lufs_i"),
        true_peak_dbtp=loud.get("true_peak_dbtp"),
        clipped_samples=0,
        measured_by="fake QA",
        measured_at="2026-11-21T20:00:00Z",
    )
