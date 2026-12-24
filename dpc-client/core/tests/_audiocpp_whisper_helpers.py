"""A `local_whisper` provider over `_fake_audiocpp_server.py`, a real child process, in a DPC home of the test's own: no
model, no card, and ffmpeg is a recorded stand-in. `ffmpeg` is an autouse fixture where it is imported."""

import stat

import pytest

from dpc_client_core.managers import audiocpp_fetcher
from dpc_client_core.music import audiocpp as ac
from dpc_client_core.music.identity import MediaTools
from dpc_client_core.providers import whisper_provider as wp
from dpc_client_core.providers.whisper_provider import LocalWhisperProvider
from tests.test_a_transcription_server_of_its_own_runs_whisper_on_audio_cpp_beside_the_music_server import (
    FakeTranscriber, runs, voice_env, whisper_package,
)
from tests.test_the_audio_cpp_server_is_started_by_dpc_and_unloads_its_model_when_it_lets_go_of_the_card import (
    RecordedFfmpeg, install_binary,
)

TURBO = "openai/whisper-large-v3-turbo"


@pytest.fixture(autouse=True)
def ffmpeg(monkeypatch):
    monkeypatch.setattr(MediaTools, "discover", classmethod(
        lambda cls, runner=None: MediaTools(ffmpeg="ffmpeg", ffprobe=None, runner=RecordedFfmpeg())))
    monkeypatch.setattr(wp, "_AUDIOCPP_SLOTS", {})
    monkeypatch.setattr(wp, "_audiocpp_source", None)
    monkeypatch.setattr(wp, "_audiocpp_home", None)
    monkeypatch.setattr(wp, "_idle_unload_source", None)
    monkeypatch.setattr(ac, "AudioCppTranscriber", FakeTranscriber)
    monkeypatch.setattr(wp, "available_ram_mib", lambda: 64_000.0)   # conftest starts it unreadable: no CPU twin would start


def audiocpp_here(tmp_path, monkeypatch, *, binary=True, package=True, modes="", card_backend=None, own_binary=None):
    """audio.cpp installed in a home of the test's own. `card_backend` is the `--backend` DPC's pinned build is given where a
    card is seen: None (cuda, the Windows build) on every host the suite runs on; `vulkan` is the Linux build. The
    platform has a build whatever the host. `own_binary` is `[music] audiocpp_binary`: a path, or True for a binary of the
    person's own that is there (on it `cuda` is the server's default and `mps` is Metal, whatever the host)."""
    home = tmp_path / "dpc"
    monkeypatch.setattr(audiocpp_fetcher, "server_backend", lambda card: card_backend if card else "cpu")
    monkeypatch.setattr(audiocpp_fetcher, "platform_problem", lambda: None)
    if binary:
        install_binary(home)
    if package:
        whisper_package(home, monkeypatch)
    if own_binary is True:
        own_binary = home / "own" / "audiocpp_server"
        own_binary.parent.mkdir(parents=True, exist_ok=True)
        own_binary.write_bytes(b"fake audiocpp_server")
        own_binary.chmod(own_binary.stat().st_mode | stat.S_IXUSR)  # off Windows a server without it is refused
    voice_env(monkeypatch, tmp_path / "record", modes)
    settings = {} if own_binary is None else {"audiocpp_binary": str(own_binary)}
    monkeypatch.setattr(wp, "_audiocpp_home", home)
    monkeypatch.setattr(wp, "_audiocpp_source", lambda: ac.read_config(lambda s, k, f=None: settings.get(k, f), home))
    return home


def provider(monkeypatch, alias="turbo", **config) -> LocalWhisperProvider:
    return LocalWhisperProvider(alias, {"type": "local_whisper", "device": "cuda", "idle_unload_s": 0, "model": TURBO,
                                        **config})


async def stop_all():
    for engine in wp.audiocpp_transcribers():
        await engine.shutdown()


def sent_languages(tmp_path):
    return [r["request"]["language"] for r in runs(tmp_path / "record")]
