"""The music player's calls of local Whisper on audio.cpp: a background align goes on when the only holder of the card is
this alias's own warm server (`whisper:<alias>:audio.cpp`), stands back for any other holder and downloads nothing; the
stored lyrics' language is told to the call; and a caller that has left by the grant starts no server."""

import asyncio
from types import SimpleNamespace

import pytest

from dpc_client_core.music.commands import MusicCommandsMixin
from dpc_client_core.music.library import MusicLibraryError
from dpc_client_core.providers import whisper_provider as wp

from tests._card_lease_helpers import BOUND, fast, hold_open, holding, music, nothing_left, until, waiting  # noqa: F401
from tests._whisper_lease_helpers import gpu_whisper

pytestmark = pytest.mark.usefixtures("fast")


@pytest.fixture
def audio(tmp_path, monkeypatch):
    monkeypatch.setattr(wp, "audio_seconds", lambda path: 100.0)
    path = tmp_path / "take.flac"
    path.write_bytes(b"fLaC fake")
    return path


def commands(tmp_path):
    svc = MusicCommandsMixin.__new__(MusicCommandsMixin)
    svc.settings = SimpleNamespace(dpc_home_dir=tmp_path, get=lambda section, key, fallback=None: fallback,
                                   get_local_transcription_max_file_size_mb=lambda: 25)
    return svc


def background(svc, p, audio, **kw):
    return asyncio.wait_for(svc._music_run_local_whisper(p, audio, trigger_download=False, non_evicting=True, **kw), BOUND)


@pytest.mark.asyncio
async def test_its_own_warm_server_is_no_other_holder_and_the_language_is_told(monkeypatch, tmp_path, audio):
    p = gpu_whisper(monkeypatch)
    await asyncio.wait_for(p.transcribe("warm"), BOUND)
    assert holding() == ["whisper:turbo:audio.cpp"]
    await background(commands(tmp_path), p, audio, language="ru")
    assert len(p.ran) == 2 and p.languages[-1] == "ru" and p.loads == 1
    assert p.is_model_loaded(), "it was warm before the run, so it stays"
    await p.shutdown_unload(timeout=2)
    await nothing_left()


@pytest.mark.asyncio
@pytest.mark.parametrize("holder", ["its own server, busy", "another alias, warm", "music"])
async def test_any_other_holder_or_its_own_busy_one_is_left_alone(monkeypatch, tmp_path, audio, holder):
    p, gate = gpu_whisper(monkeypatch), asyncio.Event()
    other, call = None, None
    if holder == "music":
        m = music()
        call = asyncio.create_task(hold_open(m.lease, "music job J", gate))
        await until(lambda: m.lease.granted)
    elif holder == "another alias, warm":
        other = gpu_whisper(monkeypatch, alias="other")
        await asyncio.wait_for(other.transcribe("warm"), BOUND)
    else:
        p.hearing.gate = gate
        call = asyncio.create_task(p.transcribe("voice"))
        await until(lambda: p.ran)
    before, ran = holding(), list(p.ran)
    with pytest.raises(MusicLibraryError) as refused:
        await background(commands(tmp_path), p, audio)
    assert refused.value.code == "card_busy" and holding() == before and p.ran == ran
    gate.set()
    if call is not None:
        await asyncio.wait_for(call, BOUND)
    for whisper in filter(None, (p, other)):
        await whisper.shutdown_unload(timeout=2)
    await nothing_left()


@pytest.mark.asyncio
async def test_with_the_package_not_here_a_background_align_starts_and_downloads_nothing(monkeypatch, tmp_path, audio):
    p = gpu_whisper(monkeypatch)
    monkeypatch.setattr(wp, "audiocpp_whisper_is_here", lambda: False)
    with pytest.raises(MusicLibraryError) as refused:
        await background(commands(tmp_path), p, audio)
    assert refused.value.code == "model_not_downloaded" and p.loads == 0 and holding() == []


@pytest.mark.asyncio
async def test_a_caller_that_left_by_the_grant_starts_no_server(monkeypatch):
    p, gone, over = gpu_whisper(monkeypatch), [], asyncio.Event()
    m = music()
    job = asyncio.create_task(hold_open(m.lease, "music job J", over))
    await until(lambda: m.lease.granted)

    async def check():
        if gone:
            raise ConnectionError("the caller left")

    call = asyncio.create_task(p.transcribe("x", wait_s=BOUND, check=check))
    await until(lambda: waiting() == ["whisper:turbo:audio.cpp"])
    gone.append(True)
    over.set()
    with pytest.raises(ConnectionError):
        await asyncio.wait_for(call, BOUND)
    await asyncio.wait_for(job, BOUND)
    assert p.loads == 0 and p.ran == [] and "whisper:turbo:audio.cpp" not in holding()
    await nothing_left()
