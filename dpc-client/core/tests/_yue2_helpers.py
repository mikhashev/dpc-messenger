"""Shared setup for the YuE2 (on audio.cpp) engine tests: a fake install under a temp DPC home
(fake `audiocpp_server`, YuE2 packages/companions, optional SheetSage2 / audio tokenizer, and
two-half voice adapters in safetensors), a supervisor that runs `_fake_audiocpp_server.py`, and
a rig with the music engine, a real job store, library, and runner."""

import asyncio
import json
import stat
import struct
from pathlib import Path

from dpc_client_core.managers.local_engine_pin_fetcher import marker_path
from dpc_client_core.music import audiocpp as ac
from dpc_client_core.music import job_schemas as js
from dpc_client_core.music.capabilities import MusicCapabilities
from dpc_client_core.music.engines import MusicEngines
from dpc_client_core.music.identity import MediaTools
from dpc_client_core.music.jobs import MusicJobStore
from dpc_client_core.music.library import MusicLibrary
from dpc_client_core.music.runner import MusicJobRunner

from tests._acestep_helpers import (
    FakeAudioCppAceStepServer,
    fake_flac,
    fake_loudness,
    fake_qa,
    install_fake_engine,
    make_engine,
)

FAKE_SERVER = Path(__file__).with_name("_fake_audiocpp_server.py")
VOICES = ("voice-ru-f-contralto-167", "voice-ru-m-bass-82")
FakeYue2Server = FakeAudioCppAceStepServer

_MODE_MAP = {
    "slow_synth": "slow_run",
    "fail_synth": "fail_run",
    "crash_on_synth": "crash_on_run",
}


def safetensors_bytes(keys, metadata=None) -> bytes:
    """A small valid safetensors file: one F32 tensor of 4 values per key."""
    header, data, off = {}, b"", 0
    if metadata:
        header["__metadata__"] = dict(metadata)
    for i, k in enumerate(keys):
        chunk = struct.pack("<4f", *([float(i)] * 4))
        header[k] = {"dtype": "F32", "shape": [2, 2], "data_offsets": [off, off + len(chunk)]}
        off += len(chunk)
        data += chunk
    hb = json.dumps(header).encode()
    return struct.pack("<Q", len(hb)) + hb + data


def install_fake_yue2(
    home: Path,
    *,
    binary=True,
    backbones=("stock",),
    vae=True,
    voices=VOICES,
    odd_adapter=False,
    sheetsage2=False,
    tokenizer=False,
) -> Path:
    if binary:
        exe = ac.default_binary(home)
        exe.parent.mkdir(parents=True, exist_ok=True)
        exe.write_bytes(b"fake audiocpp_server")
        exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
        marker_path(exe.parent).write_text(
            json.dumps({"tag": exe.parent.parent.name, "platform": exe.parent.name}),
            encoding="utf-8",
        )
    ac_models = ac.default_models_dir(home)
    for choice in backbones:
        prec_map = ac.YUE2_PRECISIONS.get(choice)
        if not prec_map:
            continue
        prec = prec_map[ac.YUE2_DEFAULT_PRECISION]
        pkg = ac_models / prec.package
        pkg.parent.mkdir(parents=True, exist_ok=True)
        pkg.write_bytes(f"backbone {choice}".encode())
        if vae:
            for comp in prec.companions:
                cpath = ac_models / comp
                cpath.parent.mkdir(parents=True, exist_ok=True)
                cpath.write_bytes(b"vae f32")
    if sheetsage2:
        prec = ac.SHEETSAGE2_PRECISIONS[ac.SHEETSAGE2_PRECISION]
        for rel in (prec.package, *prec.companions):
            path = ac_models / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"fake sheetsage2")
    if tokenizer:
        prec = ac.YUE2_AUDIO_TOKENIZER_PRECISIONS[ac.YUE2_AUDIO_TOKENIZER_PRECISION]
        for rel in (prec.package, *prec.companions):
            path = ac_models / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"fake tokenizer")

    models = home / "models" / "music" / "yue2"
    voices_dir = models / "loras" / "ruach-voices" / "voices"
    for name in voices:
        folder = voices_dir / name
        folder.mkdir(parents=True, exist_ok=True)
        keys = [f"text_encoders.layers.{i}.lora_A.weight" for i in range(2)] + [
            f"diffusion_model.layers.{i}.lora_A.weight" for i in range(3)
        ]
        (folder / f"{name}-e029.safetensors").write_bytes(safetensors_bytes(keys, {"rank": "16", "who": name}))
    if voices:
        (voices_dir / "samples").mkdir(parents=True, exist_ok=True)
        (voices_dir / "samples" / "a.mp3").write_bytes(b"mp3")
        (voices_dir / "README.md").write_text("voices")
    if odd_adapter:
        voices_dir.mkdir(parents=True, exist_ok=True)
        (voices_dir / "native-style.safetensors").write_bytes(safetensors_bytes(["layers.0.nar_mlp.lora_A"]))
    return models


def make_yue2(home: Path, *, settings=None, **kw) -> FakeAudioCppAceStepServer:
    return make_engine(home, settings=settings, **kw)


def yue2_params(**over):
    params = {
        "lyrics": "[verse]\nТысячи умов, один огонь\nсветит сквозь ночь\n",
        "style": "indie rock, male vocal",
        "variants": 2,
        "duration_s": 60,
        "seed": 42,
    }
    params.update(over)
    return params


class DualRig:
    """One `audio.cpp` supervisor serving both YuE2 and ACE-Step, a job store, a library, and a
    runner over one temp DPC home."""

    def __init__(self, home: Path, *, start_runner=True, yue2_settings=None, ace_settings=None):
        self.home = home
        merged = {**(ace_settings or {}), **(yue2_settings or {})}
        self.yue2 = self.ace = make_yue2(home, settings=merged)
        self.engines = MusicEngines({ac.KEY: self.yue2}, default=js.ENGINE_YUE2, poll_s=0.05)
        self.store = MusicJobStore(home, capabilities=MusicCapabilities(engines=dict(self.engines.items())))
        self.store.open()
        self.library = MusicLibrary(home, tools=MediaTools(ffmpeg=None, ffprobe=None), save_delay_s=0.01)
        self.events = []
        self.runner = MusicJobRunner(
            self.store,
            self.engines,
            self._library,
            dpc_home=home,
            converter=fake_flac,
            on_job_change=self.events.append,
            card_poll_s=0.05,
            engine_poll_s=0.02,
            loudness_meter=fake_loudness,
            qa_meter=fake_qa,
        )
        self._start_runner = start_runner

    async def _library(self):
        return self.library

    def propose(self, params):
        """Create a job as `propose_music_job` does: the store, then wake the runner."""
        job = self.store.create_job("generate_from_text", params)
        self.runner.wake()
        return job

    async def __aenter__(self):
        await self.library.open()
        if self._start_runner:
            self.runner.start()
        return self

    async def __aexit__(self, *exc):
        await self.runner.stop()
        await self.engines.shutdown()
        await self.library.stop()

    async def wait_for(self, job_id, states, timeout=60.0):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        terminal = (js.REVIEW, js.FAILED, js.CANCELLED, js.UNSUPPORTED)
        while True:
            job = self.store.get_job(job_id)
            if job["state"] in states:
                if job["state"] not in terminal or self.runner.current_job_id != job_id:
                    await asyncio.sleep(0)
                    return self.store.get_job(job_id)
            if loop.time() > deadline:
                raise AssertionError(f"job {job_id} is {job['state']} ({job.get('state_reason')}), not {states}")
            await asyncio.sleep(0.02)


def install_both(home: Path, **kw) -> None:
    install_fake_yue2(home, **kw)
    install_fake_engine(home, binary=False, models=True)


def yue2_env(monkeypatch, modes="", record=None):
    parts = ["yue2", "ace_step"]
    for raw in modes.split(","):
        m = raw.strip()
        if not m:
            continue
        mapped = _MODE_MAP.get(m, m)
        if mapped not in parts:
            parts.append(mapped)
    monkeypatch.setenv("FAKE_AUDIOCPP_MODE", ",".join(parts))
    if record is not None:
        monkeypatch.setenv("FAKE_AUDIOCPP_RECORD", str(record))
    else:
        monkeypatch.delenv("FAKE_AUDIOCPP_RECORD", raising=False)
