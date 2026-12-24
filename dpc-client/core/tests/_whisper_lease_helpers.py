"""A local Whisper provider over a fake audio.cpp server: no process, no model, no card.

`gpu_whisper` builds a real `LocalWhisperProvider` with an explicit `device`; the server its calls run on is
`HearingServer`, a real `AudioCppTranscriber` (its card lease, its use, its yield, its run gate and its idle stop are the
real ones) whose process, start and request are stand-ins. `gate`, when given, holds every request until it is set.
"""

import asyncio
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

from dpc_client_core.music import audiocpp
from dpc_client_core.music.engine_base import MusicEngineError
from dpc_client_core.providers import whisper_provider as wp
from dpc_client_core.providers.whisper_provider import LocalWhisperProvider

_REAL_TRANSCRIBER = audiocpp.AudioCppTranscriber


class Hearing:
    """What one alias's fake server does, and what it was asked: the paths (`ran`) and the languages, in order.
    `answer` is the text it hears; `song`, when set, the whole answer of a call that asks for word times; `error`,
    when set, is raised once the request is out."""

    def __init__(self, *, gate: Optional[asyncio.Event] = None, load_fails: bool = False, answer: str = "{path}",
                 run_s: Optional[float] = None):
        self.gate, self.load_fails, self.answer, self.run_s = gate, load_fails, answer, run_s
        self.song: Optional[Dict[str, Any]] = None
        self.error: Optional[Exception] = None
        self.loads = 0
        self.unloads = 0
        self.ran: List[Any] = []
        self.languages: List[str] = []


_HEARINGS: Dict[str, Hearing] = {}


class HearingServer(_REAL_TRANSCRIBER):
    """`AudioCppTranscriber` with a stand-in for the process, the start and the request."""

    @property
    def hearing(self) -> Hearing:
        return _HEARINGS.setdefault(self.alias, Hearing())

    def problem(self) -> Optional[str]:
        return None

    def whisper_registration(self) -> Any:
        return None

    def sweep_inputs(self, *_a: Any, **_kw: Any) -> None:
        pass

    async def start(self, models: Any = ()) -> None:
        if self.alive():
            return
        self.hearing.loads += 1
        if self.hearing.load_fails:
            raise MusicEngineError("start_failed", "fake")
        self.reload_config()
        self._proc = SimpleNamespace(returncode=None, pid=None)
        self._last_used = time.monotonic()
        self._set_state("running")
        if self.config.idle_stop_s < wp._NEVER_IDLE_S:
            self._idle_task = asyncio.ensure_future(self._idle_loop())

    async def _stop_proc(self, proc: Any, why: str) -> None:
        self.hearing.unloads += 1
        proc.returncode = 0
        self._proc = None

    async def run_task(self, model: str, request: Any, *, source: Any = None, on_sent: Any = None,
                       **_kw: Any) -> Dict[str, Any]:
        # As the call wrote it: a bare "/a.wav" is not turned into Windows's own spelling, a real file keeps it.
        path = str(source) if Path(source).drive else Path(source).as_posix()
        self.hearing.ran.append(path)
        self.hearing.languages.append(request["language"])
        if on_sent is not None:
            on_sent()
        if self.hearing.gate is not None:
            await self.hearing.gate.wait()
        if self.hearing.error is not None:
            raise self.hearing.error
        return {"text": self.hearing.answer.format(path=path, alias=self.alias), "language": "en"}

    async def _hear_a_song(self, source: Path, lang: str, audio_s: Any, on_sent: Any, answered: Any) -> Dict[str, Any]:
        raw = await self.run_task("whisper", {"language": lang}, source=source, on_sent=on_sent)
        answered()
        return self._answer(raw, lang, audio_s) if self.hearing.song is None else dict(self.hearing.song)


class CountedWhisper(LocalWhisperProvider):
    """The real provider, with its fake server's counts readable on it, as the tests ask for them."""

    @property
    def hearing(self) -> Hearing:
        return _HEARINGS[self.alias]

    loads = property(lambda self: self.hearing.loads)
    unloads = property(lambda self: self.hearing.unloads)
    ran = property(lambda self: self.hearing.ran)
    languages = property(lambda self: self.hearing.languages)


def audiocpp_stand_in(monkeypatch) -> None:
    """The settings of an audio.cpp binary of the person's own (so `cuda` is the server's default and no platform is
    asked), its Whisper package here, and `HearingServer` in the engine's place."""
    if getattr(audiocpp, "AudioCppTranscriber") is HearingServer:
        return
    home = Path(tempfile.mkdtemp(prefix="dpc-whisper-"))
    config = audiocpp.AudioCppConfig(binary=home / "own" / "audiocpp_server", models_dir=home / "models",
                                     default_binary=home / "dpc" / "audiocpp_server")
    monkeypatch.setattr(audiocpp, "AudioCppTranscriber", HearingServer)
    monkeypatch.setattr(wp, "_audiocpp_source", lambda: config)
    monkeypatch.setattr(wp, "audiocpp_whisper_is_here", lambda: True)
    monkeypatch.setattr(wp, "_audiocpp_home", home)
    monkeypatch.setattr(wp, "_AUDIOCPP_SLOTS", {})
    _HEARINGS.clear()


def gpu_whisper(monkeypatch, alias: str = "turbo", *, device: str = "cuda", idle_s: float = 0,
                gate: Optional[asyncio.Event] = None, load_fails: bool = False) -> CountedWhisper:
    audiocpp_stand_in(monkeypatch)
    _HEARINGS[alias] = Hearing(gate=gate, load_fails=load_fails)
    return CountedWhisper(alias, {"type": "local_whisper", "device": device, "idle_unload_s": idle_s,
                                  "model": "openai/whisper-large-v3-turbo"})


def server_of(p: LocalWhisperProvider) -> HearingServer:
    """The server `p`'s calls run on, built now if no call has built it."""
    return p._current_owner()._audiocpp_slot().engine


def lease_of(p: LocalWhisperProvider):
    return server_of(p).card_lease


def cpu_twin(monkeypatch, p: LocalWhisperProvider, *, gate: Optional[asyncio.Event] = None,
             load_fails: bool = False, run_s: Optional[float] = None,
             idle_s: Optional[float] = 0) -> CountedWhisper:
    """The CPU twin of `p` (ADR-052 L12, S3d), built as `p` builds it, over a fake server like `gpu_whisper`'s.
    With `run_s`, each warm call is recorded as having taken that many seconds (`_note_run`), as a real one records its
    speed. `idle_s` is its idle stop (0: off, so no timer outlives the test; None: as built)."""
    twin = p._the_cpu_twin()
    if idle_s is not None:
        twin.config["idle_unload_s"] = idle_s
    twin.__class__ = CountedWhisper
    _HEARINGS[twin.alias] = Hearing(gate=gate, load_fails=load_fails, answer="cpu {path}")
    real_note = twin._note_run
    monkeypatch.setattr(twin, "_note_run", lambda audio_s, song, cold, seconds: (
        real_note(audio_s, song, False, run_s) if run_s is not None else None))
    return twin


def warm(p: LocalWhisperProvider) -> None:
    """`p`'s server up, as an earlier call leaves it (without the lease's use: `lease_of(p)` stays free)."""
    server = server_of(p)
    server._proc = SimpleNamespace(returncode=None, pid=None)
    server._set_state("running")


@pytest.fixture
def slow_cpu(monkeypatch):
    """A CPU that hears one second of audio a second after a 3 s start: the route tests compare with these figures of
    their own, so that a new measurement in `_START_FIGURES` does not move their borders."""
    monkeypatch.setitem(wp._START_FIGURES, "cpu", {"start_s": 3.0, "voice": (0.5, 1.0), "song": (0.5, 0.7)})


def host_ram(monkeypatch, mib: Optional[float]) -> None:
    """What `psutil` would say is available, in MiB (None: unreadable, as conftest starts it)."""
    monkeypatch.setattr(wp, "available_ram_mib", lambda: mib)


def l12_settings(monkeypatch, **values) -> None:
    """L12's `[local_transcription]` numbers as the settings source would give them."""
    monkeypatch.setattr(wp, "_cpu_route_source", lambda: dict(values))
